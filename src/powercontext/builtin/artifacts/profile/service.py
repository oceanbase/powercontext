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
from sqlalchemy import bindparam, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.profile.models import (
    PROFILE_ARTIFACT_ID,
    PROFILE_SOURCE_WINDOW_BINDING,
    Profile,
    ProfileActivationMode,
    ProfileAttributePatch,
    ProfileCandidateProposal,
    ProfileContent,
    ProfileDraft,
    ProfileFlushResult,
    ProfileGeneration,
    ProfilePolicy,
    ProfileSnapshot,
    ProfileSourceKey,
    SourceWindow,
    normalize_profile_markdown,
)
from powercontext.builtin.artifacts.profile.structured import (
    StructuredProfileOutputError,
    can_shrink_window,
    generate_structured,
    log_invalid_output,
)
from powercontext.builtin.persistence.artifacts import ArtifactRepository, with_artifact_content
from powercontext.builtin.persistence.candidates import CandidateRepository
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.database import SELECTION_BATCH_SIZE, AsyncDatabase, is_transaction_contention
from powercontext.builtin.persistence.errors import GenerationConflictError, RepositoryNotFoundError
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.profile import ProfilePolicyRepository, bound_subject
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.tables import ARTIFACT_HEADS_TABLE, PROFILE_POLICIES_TABLE
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    attach_diagnostics,
    observe_processing_failure,
)
from powercontext.builtin.profile_config import (
    AttributeSelection,
    ProfileAttributeConfig,
    ProfileDefaultPolicy,
    field_fingerprints,
)
from powercontext.builtin.records import BaseValueConflictError, BaseValueNotFoundError, InvalidBaseAccessRequestError
from powercontext.builtin.review.models import CandidateStatus
from powercontext.builtin.scope.errors import ScopeNotFoundError
from powercontext.builtin.scope.repository import ScopeRepository
from powercontext.builtin.source_eligibility import is_generation_eligible
from powercontext.builtin.sources import SourceCursor
from powercontext.errors import RevisionConflictError

if TYPE_CHECKING:
    from powercontext.builtin.artifacts.prompt.service import PromptService
    from powercontext.builtin.runtime.processing_execution import ScopeInvocation


class ProfileGenerationInput(BaseModel):
    previous_content: str | None
    sources: tuple[str, ...]


class ProfileGenerationOutput(BaseModel):
    content: str | None = None


class ProfileGenerator(Protocol):
    async def generate(self, value: ProfileGenerationInput, /) -> str | None: ...


def _profile_prompt_refs(operation):
    # Import locally because Prompt Definitions import the Profile generation contract.
    from powercontext.builtin.artifacts.prompt.service import current_prompt

    selection = current_prompt(operation)
    return () if selection is None or selection.artifact is None else (selection.artifact,)


async def _generate_within_budget(
    generator: ProfileGenerator, window: tuple[Any, ...], previous_content: str | None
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
            return await _generate_profile_prefix(generator, window, previous_content)
    except TimeoutError as error:
        if not deadline.expired():
            raise
        from powercontext.builtin.inference import InferenceTimeoutError

        raise InferenceTimeoutError("profile.generate", timeout or 0) from error


async def _generate_profile_prefix(generator, window, previous_content):
    from powercontext.builtin.inference import InferenceBudgetExceededError

    candidates = window
    while True:
        eligible = tuple(item for item in candidates if is_generation_eligible(item.value))
        if not eligible:
            return (), candidates[-1].journal_position, None
        try:
            markdown = await generator.generate(
                ProfileGenerationInput(
                    previous_content=previous_content,
                    sources=tuple(item.value.model_dump_json() for item in eligible),
                )
            )
        except InferenceBudgetExceededError as error:
            if not can_shrink_window(error, len(candidates)):
                raise
            candidates = candidates[: max(1, len(candidates) // 2)]
            continue
        return eligible, candidates[-1].journal_position, markdown


class RelationalProfileService:
    def __init__(
        self,
        database: AsyncDatabase,
        sources: SourceRepository,
        artifacts: ArtifactRepository,
        candidates: CandidateRepository,
        *,
        generator: ProfileGenerator | None = None,
        default_policy: ProfileDefaultPolicy | None = None,
        prompt_service: PromptService | None = None,
        id_factory: Callable[[str], str] | None = None,
        max_sources: int = 32,
    ):
        if not 1 <= max_sources <= 32:
            raise ValueError("profile window size must be between 1 and 32")  # noqa: TRY003
        self.database = database
        self.sources = sources
        self.artifacts = artifacts
        self.candidates = candidates
        self.policies = ProfilePolicyRepository()
        self.default_policy = default_policy or ProfileDefaultPolicy()
        self.cursors = SourceCursorRepository()
        self.generator = generator
        self.generator_factory: Callable[[], Awaitable[ProfileGenerator | None]] | None = None
        self._prompt_service = prompt_service
        self.operation_context: Callable[[], AbstractAsyncContextManager[Any]] = nullcontext
        self.scheduled_runner: Callable[[str, int], Awaitable[ProfileFlushResult]] | None = None
        self.max_sources = max_sources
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
        attributes: AttributeSelection | None = None,
    ) -> ProfilePolicy:
        try:
            async with self.database.transaction() as connection:
                if await ScopeRepository().get(connection, scope_id) is None:
                    raise ScopeNotFoundError(scope_id)
                intents = ArtifactProcessingIntentRepository()
                await intents.ensure(connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING)
                await intents.load(connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING, for_update=True)
                current = await self.policies.get(connection, scope_id, for_update=True)
                if (0 if current is None else current.version) != expected_version:
                    raise BaseValueConflictError("profile_policy", (scope_id,))
                selection = False if current is None else current.attributes
                subject = None if current is None else current.subject_key
                if attributes is not None:
                    selection = ProfileAttributeConfig(attributes=attributes).attributes
                    if selection:
                        subject = await bound_subject(connection, scope_id, subject)
                if current is None:
                    updated = await self.policies.create(
                        connection,
                        scope_id,
                        enabled=generation_enabled,
                        activation_mode=activation_mode,
                        attributes=selection,
                        subject_key=subject,
                    )
                else:
                    updated = await self.policies.update(
                        connection,
                        current,
                        generation_enabled=generation_enabled,
                        activation_mode=activation_mode,
                        attributes=selection,
                        subject_key=subject,
                    )
                await intents.mark_dirty(connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING)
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

    async def patch_attributes(
        self,
        scope_id: str,
        patch: ProfileAttributePatch,
        *,
        caller: str,
        expected_revision: int | None = None,
        authorize_snapshot=None,
        authorize_commit=None,
        on_commit=None,
    ) -> Profile:
        from powercontext.builtin.artifacts.profile.attributes import patch_attributes

        return await patch_attributes(
            self,
            scope_id,
            patch,
            caller=caller,
            expected_revision=expected_revision,
            authorize_snapshot=authorize_snapshot,
            authorize_commit=authorize_commit,
            on_commit=on_commit,
        )

    def applicable(self, policy: ProfilePolicy | None, proposal: ProfileCandidateProposal) -> bool:
        fields = self.default_policy.fields_for(policy.attributes) if policy is not None else {}
        return (proposal.attributes is not None) == bool(fields) and proposal.field_fingerprints == field_fingerprints(
            fields
        )

    async def invalidate_pending(self, connection, policy, *, except_id=None, structured_only=False):
        # Dream candidates are independent of the ordinary policy pointer.
        pending = policy.pending_candidate_id
        cursor = None
        while True:
            page = await self.candidates.list(
                connection, policy.scope_id, status=CandidateStatus.PENDING, family="profile", cursor=cursor, limit=32
            )
            for candidate in page.candidates:
                if structured_only and candidate.proposal.attributes is None:
                    continue
                if candidate.candidate_id == pending:
                    pending = None
                if candidate.candidate_id != except_id:
                    await self.candidates.reject(
                        connection,
                        policy.scope_id,
                        candidate.candidate_id,
                        candidate.version,
                        "Superseded by a new Profile revision",
                    )
            cursor = page.next_cursor
            if cursor is None:
                break
        return await self.policies.update(connection, policy, pending_candidate_id=pending)

    async def _pending(self, connection, policy):
        if policy.pending_candidate_id is None:
            return None
        candidate = await self.candidates.get(connection, policy.scope_id, policy.pending_candidate_id)
        if self.applicable(policy, candidate.proposal):
            return candidate.candidate_id
        await self.candidates.reject(
            connection,
            policy.scope_id,
            candidate.candidate_id,
            candidate.version,
            "Effective Profile field definitions changed",
        )
        await self.policies.update(connection, policy, pending_candidate_id=None)
        return None

    async def _initial_window(self, connection, scope_id, selection, limit, after):
        if not selection or len(selection) > limit:
            raise InvalidBaseAccessRequestError("initial_sources", "expected a bounded, non-empty selection")
        try:
            items = await self.sources.get_many(connection, scope_id, tuple(key.as_ref() for key in selection))
        except RepositoryNotFoundError:
            raise InvalidBaseAccessRequestError("initial_sources", "unknown Source") from None
        if len(items) != len(selection) or any(
            item.journal_position > after or not is_generation_eligible(item.value) for item in items
        ):
            raise InvalidBaseAccessRequestError("initial_sources", "expected distinct, consumed original Sources")
        return items

    async def flush(
        self,
        scope_id: str,
        *,
        high_watermark: int | None = None,
        initial_sources: Sequence[ProfileSourceKey] | None = None,
        authorize_snapshot: Callable[[Profile | None], Awaitable[None]] | None = None,
        on_commit=None,
        processing: ScopeInvocation | None = None,
        authorize_commit: Callable[[AsyncConnection, Profile | None], Awaitable[None]] | None = None,
    ) -> ProfileFlushResult:
        async with self.operation_context():
            return await self._flush(
                scope_id,
                high_watermark=high_watermark,
                initial_sources=initial_sources,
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
        initial_sources: Sequence[ProfileSourceKey] | None = None,
        authorize_snapshot: Callable[[Profile | None], Awaitable[None]] | None = None,
        on_commit=None,
        processing: ScopeInvocation | None = None,
        authorize_commit: Callable[[AsyncConnection, Profile | None], Awaitable[None]] | None = None,
    ) -> ProfileFlushResult:
        async with self.database.transaction() as connection:
            if processing is not None:
                await processing.start(connection)
            policy = await self.policies.get(connection, scope_id, for_update=True)
            cursor = await self.cursors.load(connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING)
            after = 0 if cursor is None else cursor.cursor.sequence
            high = await self.sources.journal_position(connection, scope_id)
            high = high if high_watermark is None else min(high, high_watermark)
            base: dict[str, Any] = {"previous_cursor": after, "current_cursor": after, "high_watermark": high}
            current = await self.latest(connection, scope_id)
            fields = {} if policy is None else self.default_policy.fields_for(policy.attributes)
            if policy is not None and policy.pending_candidate_id is not None:
                if authorize_commit is not None:
                    await authorize_commit(connection, current)
                pending = await self._pending(connection, policy)
                if pending is None:
                    if processing is not None:
                        await processing.complete(connection, remaining_work=True)
                    return ProfileFlushResult(status="conflict", **base)
                if initial_sources is not None:
                    raise BaseValueConflictError("profile_candidate", (scope_id,))
                if processing is not None:
                    await processing.complete(connection, remaining_work=True)
                return ProfileFlushResult(status="review_pending", candidate_id=pending, **base)
            if (
                policy is None
                or not policy.generation_enabled
                or (current is not None and current.content.attributes is not None and not fields)
            ):
                if authorize_commit is not None:
                    await authorize_commit(connection, current)
                if processing is not None:
                    await processing.complete(connection, remaining_work=after < high)
                return ProfileFlushResult(status="disabled", **base)
            limit = min(self.max_sources, 32 - int(current is not None))
            if initial_sources is not None:
                if current is not None or not fields:
                    raise BaseValueConflictError("profile_initial_sources", (scope_id,))
                window = await self._initial_window(connection, scope_id, initial_sources, limit, after)
            else:
                window = tuple(
                    item
                    for item in await self.sources.list(connection, scope_id, after=after, limit=limit)
                    if item.journal_position <= high
                )
            if not window and authorize_commit is not None:
                await authorize_commit(connection, current)
            if not window and processing is not None:
                await processing.complete(connection, remaining_work=False)
        if not window:
            return ProfileFlushResult(status="noop", **base)
        # Authorize the exact Head used by generation. The commit CAS below also
        # rejects a Head created or changed after this snapshot was authorized.
        if authorize_snapshot is not None:
            await authorize_snapshot(current)
        operation = "profile.generate_structured" if fields else "profile.generate"
        prompt_refs = ()
        snapshot = None
        skipped = False
        if any(is_generation_eligible(item.value) for item in window):
            binding = nullcontext() if self._prompt_service is None else self._prompt_service.bind(scope_id, operation)
            async with binding:
                prompt_refs = _profile_prompt_refs(operation)
                if initial_sources is not None and len(window) + len(prompt_refs) > 32:
                    raise InvalidBaseAccessRequestError("initial_sources", "too many references")
                window = window[: 32 - int(current is not None) - len(prompt_refs)]
                evidence, through, snapshot = await self._generate(
                    window, current, fields, policy.subject_key, initial_sources is None
                )
                skipped = bool(fields and evidence and snapshot is None)
                if snapshot is not None and (
                    (fields and snapshot.attributes is None)
                    or (current is not None and snapshot == current.content.snapshot())
                ):
                    snapshot = None
        else:
            evidence = ()
            through = window[-1].journal_position
        if initial_sources is not None:
            through = after
        async with observe_processing_failure(
            "profile", "profile.commit_generated", scope_id, storage_location="profile-generation-storage"
        ):
            try:
                async with self.database.transaction() as connection:
                    if processing is not None:
                        await processing.guard(connection)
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
                    if snapshot is not None and fields and policy.activation_mode == "automatic":
                        updated = await self.invalidate_pending(connection, policy)
                    else:
                        updated = await self.policies.update(connection, policy)
                    refs = tuple(item.ref for item in evidence)
                    parents = () if current is None else (current.as_ref(),)
                    artifacts = (*parents, *prompt_refs)
                    origin = (
                        {"source_window": SourceWindow(after=after, through=through)}
                        if initial_sources is None
                        else {"initial_sources": refs}
                    )
                    metadata: dict[str, Any] = dict(
                        generator_id=PROFILE_SOURCE_WINDOW_BINDING,
                        generator_version="2" if fields else "1",
                        created_at=datetime.now(UTC),
                        **origin,
                    )
                    candidate_id = None
                    candidate = None
                    artifact = None
                    if snapshot is not None and policy.activation_mode == "review_required":
                        candidate_id = self.id_factory("candidate")
                        candidate = await self.candidates.create(
                            connection,
                            scope_id,
                            candidate_id,
                            "profile",
                            snapshot.propose(**metadata),
                            sources=refs,
                            artifacts=artifacts,
                            target=None if current is None else current.as_ref(),
                            reason="New source evidence",
                        )
                        await self.policies.update(connection, updated, pending_candidate_id=candidate_id)
                    else:
                        if snapshot is not None:
                            draft = ProfileDraft(
                                content=snapshot.publish(ProfileGeneration(mode="automatic", **metadata)),
                                sources=refs,
                                artifacts=artifacts,
                            )
                            artifact = (
                                await self.artifacts.create(connection, scope_id, PROFILE_ARTIFACT_ID, draft)
                                if current is None
                                else await self.artifacts.revise(connection, scope_id, current, draft)
                            )
                        if initial_sources is None:
                            await self.cursors.save(
                                connection,
                                scope_id,
                                PROFILE_SOURCE_WINDOW_BINDING,
                                SourceCursor(sequence=through),
                                expected_generation=None if cursor is None else cursor.generation,
                            )
                    if on_commit is not None:
                        await on_commit(connection, artifact, candidate)
                    if processing is not None:
                        await processing.complete(connection, remaining_work=candidate_id is not None or through < high)
                    result = ProfileFlushResult(
                        status="review_pending" if candidate_id else ("updated" if artifact else "noop"),
                        previous_cursor=after,
                        current_cursor=after if candidate_id else through,
                        high_watermark=high,
                        processed_source_count=len(evidence),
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
                if skipped:
                    log_invalid_output("blocked")
                if isinstance(error, OperationalError) and not is_transaction_contention(error):
                    raise
                async with self.database.transaction() as connection:
                    refreshed = await self.cursors.load(connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING)
                return ProfileFlushResult(
                    status="conflict",
                    previous_cursor=after,
                    current_cursor=0 if refreshed is None else refreshed.cursor.sequence,
                    high_watermark=high,
                    processed_source_count=len(evidence),
                )

            else:
                if skipped:
                    log_invalid_output("skipped")
                return result

    async def _generate(self, window, current, fields, subject_key, shrink):
        generator = self.generator
        if generator is None and self.generator_factory is not None:
            generator = self.generator = await self.generator_factory()
        if generator is None:
            from powercontext.builtin.review.generation import GenerationCapabilityUnavailableError

            raise GenerationCapabilityUnavailableError("profile")
        if fields:
            return await generate_structured(
                generator,
                window,
                None if current is None else current.content,
                fields,
                allow_skip=self.default_policy.on_invalid_output == "skip",
                shrink=shrink,
                subject_key=subject_key,
            )
        previous_content = None if current is None else current.content.content
        evidence, through, markdown = await _generate_within_budget(generator, window, previous_content)
        if markdown is not None:
            try:
                markdown = normalize_profile_markdown(markdown)
            except ValueError as error:
                from powercontext.builtin.inference import InvalidInferenceOutputError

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
        return evidence, through, None if markdown is None else ProfileSnapshot(content=markdown)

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
                    if result.status in {"disabled", "review_pending", "conflict"} or result.current_cursor >= high:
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
                    if isinstance(result, StructuredProfileOutputError):
                        continue
                    logging.getLogger(__name__).warning("Profile scan failed: %s", type(result).__name__)
            last = scope_ids[-1]
