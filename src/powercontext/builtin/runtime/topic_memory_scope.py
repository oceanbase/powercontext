# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Topic-owned finite input snapshots behind generic Scope invocations."""

from __future__ import annotations

from dataclasses import dataclass, replace

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING
from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryGenerationError
from powercontext.builtin.inference.errors import (
    InferenceBudgetExceededError,
    InferenceTimeoutError,
    InvalidInferenceOutputError,
)
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import ArtifactProcessingClaimLostError, GenerationConflictError
from powercontext.builtin.persistence.generation_sources import require_processing_enabled
from powercontext.builtin.persistence.processing import ArtifactProcessingPendingRepository, lock_source_head
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.tables import SOURCE_JOURNAL_HEADS_TABLE, TOPIC_MEMORY_PROCESSING_TARGETS_TABLE
from powercontext.builtin.persistence.topic_memory_recovery import observe_topic_memory_block
from powercontext.builtin.processing_diagnostics import (
    attach_diagnostics,
    diagnostics_of,
    safe_classify_processing_error,
)
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingBlock,
    ArtifactProcessingBlockedError,
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerCompletion,
    ArtifactProcessingWorkerOutcome,
)
from powercontext.builtin.runtime.processing_schedule import cursor_time
from powercontext.builtin.runtime.topic_memory_processing import (
    MAX_TOPIC_MEMORY_WINDOW_SOURCES,
    ArtifactProcessingWaveKind,
    TopicMemoryCommitAuthorizer,
    TopicMemoryProcessor,
    TopicMemoryWindowAssignment,
    TopicMemoryWindowSelector,
)
from powercontext.builtin.sources import SourceCursor
from powercontext.builtin.sources.origin_cursor import OriginWindow, origin_retry


@dataclass(frozen=True, slots=True)
class TopicMemoryProcessingTarget:
    """One immutable target retained through partial commits and crashes."""

    target_request_generation: int
    source_through: int
    captured_flush_generation: int
    observed_dirty_generation: int


async def topic_memory_processing_block(
    connection: AsyncConnection, scope_id: str, binding_name: str, *, dream_enabled: bool = False
) -> ArtifactProcessingBlock | None:
    """Check only the current Cursor, target/head and durable work allowance.

    Input selection, projections, token estimation and models stay in the
    Worker. A finished target must still be allowed to retire its intent.
    """
    if dream_enabled:
        from powercontext.builtin.dream.bindings import operations_for_binding
        from powercontext.builtin.persistence.dream import DreamRepository

        # Exact Dream requests have their own evidence and budget; an exhausted
        # automatic Source window must not prevent their Worker from starting.
        pending = await DreamRepository().next_pending(
            connection, scope_id, operations_for_binding(binding_name), binding=binding_name
        )
        if pending is not None:
            return None
    block = await observe_topic_memory_block(connection, scope_id, binding_name, worker_stopped=True)
    if block is None:
        return None
    return ArtifactProcessingBlock(
        key=block.block_id,
        stage="topic_memory",
        error_code=block.error_code,
        details=tuple(
            (name, value)
            for name in ("source_after", "source_through", "attempts", "requests", "tokens")
            if (value := getattr(block, name)) is not None
        ),
    )


class TopicMemoryScopeProcessor:
    """Finish an existing target, then at most one newly claimed snapshot.

    Request generation limits acknowledgment, not input reads. A snapshot is
    frozen in the Worker, so all sources committed before that transaction may
    be included even when a newer invocation was accepted meanwhile.
    """

    def __init__(
        self,
        database: AsyncDatabase,
        processor: TopicMemoryProcessor,
        selector: TopicMemoryWindowSelector,
        *,
        cursors: SourceCursorRepository | None = None,
        intents: ArtifactProcessingIntentRepository | None = None,
        pending: ArtifactProcessingPendingRepository | None = None,
        commit_authorizer: TopicMemoryCommitAuthorizer | None = None,
        source_window_limit: int = MAX_TOPIC_MEMORY_WINDOW_SOURCES,
        independent_cursors: bool = True,
    ) -> None:
        if type(source_window_limit) is not int or source_window_limit < 1:
            raise TopicMemoryGenerationError("invalid_window")
        self._database = database
        self._processor = processor
        self._selector = selector
        self._independent_cursors = independent_cursors
        self._cursors = SourceCursorRepository() if cursors is None else cursors
        self._intents = ArtifactProcessingIntentRepository() if intents is None else intents
        self._pending = ArtifactProcessingPendingRepository() if pending is None else pending
        self._commit_authorizer = commit_authorizer
        self._source_window_limit = min(source_window_limit, MAX_TOPIC_MEMORY_WINDOW_SOURCES)

    async def process(self, assignment: ArtifactProcessingWorkAssignment, /) -> ArtifactProcessingWorkerCompletion:
        if (
            assignment.binding_name != TOPIC_MEMORY_SOURCE_WINDOW_BINDING
            or assignment.artifact_family != "topic-memory"
            or assignment.claimed_request_generation < 1
        ):
            raise TopicMemoryGenerationError("invalid_invocation")
        try:
            # An old G0 target may survive while the dispatcher now claims G1.
            # Retire G0 atomically before freezing G1; never extend an active H.
            did_work = False
            for _ in range(2):
                target = await self._target(assignment)
                if target is None:
                    return ArtifactProcessingWorkerCompletion(noop=not did_work)
                result = await self._process_target(assignment, target)
                if result.outcome is not ArtifactProcessingWorkerOutcome.SUCCEEDED:
                    return result
                did_work = did_work or not result.noop
                if target.target_request_generation == assignment.claimed_request_generation:
                    return replace(result, noop=not did_work)
        except ArtifactProcessingClaimLostError:
            return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.LEADERSHIP_LOST)
        except GenerationConflictError:
            return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)
        except TopicMemoryGenerationError as error:
            return await self._generation_failure(assignment, error)
        raise TopicMemoryGenerationError("target_did_not_converge")

    async def _generation_failure(
        self, assignment: ArtifactProcessingWorkAssignment, error: TopicMemoryGenerationError
    ) -> ArtifactProcessingWorkerCompletion:
        try:
            async with self._database.transaction() as connection:
                block = await topic_memory_processing_block(connection, assignment.scope_id, assignment.binding_name)
                # The check locks the Source head first and may record the block; the intent row is locked
                # last. Without the claim its writes roll back.
                await self._require_claim(connection, assignment)
        except ArtifactProcessingClaimLostError:
            return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.LEADERSHIP_LOST)
        if block is not None and block.error_code == error.code:
            blocked = ArtifactProcessingBlockedError(block)
            attach_diagnostics(
                blocked,
                diagnostics_of(error) or safe_classify_processing_error(error),
            )
            raise blocked from error
        raise error

    async def _target(self, assignment: ArtifactProcessingWorkAssignment) -> TopicMemoryProcessingTarget | None:
        async with self._database.transaction() as connection:
            # Lock the Source head before the intent, matching capture's order.
            # SQLite's no-op UPDATE also establishes a real write transaction.
            await lock_source_head(connection, assignment.scope_id)
            try:
                intent = await self._require_claim(connection, assignment)
            except ArtifactProcessingClaimLostError:
                # Acknowledging ends the claim, so a replay of a handled invocation finds none.
                # It must not create a fresh target or read new input.
                handled = await self._intents.load(connection, assignment.scope_id, assignment.binding_name)
                if handled is not None and handled.handled_generation >= assignment.claimed_request_generation:
                    return None
                raise
            await require_processing_enabled(connection, assignment.scope_id, for_update=True)
            if assignment.claimed_request_generation > intent.requested_generation:
                raise TopicMemoryGenerationError("unaccepted_invocation")
            # A replay must not create a fresh target or read new input.
            if intent.handled_generation >= assignment.claimed_request_generation:
                return None
            table = TOPIC_MEMORY_PROCESSING_TARGETS_TABLE
            row = (
                (
                    await connection.execute(
                        select(table)
                        .where(table.c.scope_id == assignment.scope_id, table.c.binding_name == assignment.binding_name)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is not None:
                target = TopicMemoryProcessingTarget(
                    target_request_generation=int(row["target_request_generation"]),
                    source_through=int(row["source_through"]),
                    captured_flush_generation=int(row["captured_flush_generation"]),
                    observed_dirty_generation=int(row["observed_dirty_generation"]),
                )
                if target.target_request_generation > assignment.claimed_request_generation:
                    raise GenerationConflictError(
                        assignment.binding_name, assignment.claimed_request_generation, target.target_request_generation
                    )
                return target
            head = await self._head(connection, assignment.scope_id)
            pending = await self._pending.load(
                connection, assignment.scope_id, assignment.binding_name, for_update=True
            )
            target = TopicMemoryProcessingTarget(
                target_request_generation=assignment.claimed_request_generation,
                source_through=head,
                captured_flush_generation=0 if pending is None else pending.flush_generation,
                observed_dirty_generation=intent.dirty_generation,
            )
            await connection.execute(
                insert(table).values(
                    scope_id=assignment.scope_id,
                    binding_name=assignment.binding_name,
                    target_request_generation=target.target_request_generation,
                    source_through=target.source_through,
                    captured_flush_generation=target.captured_flush_generation,
                    observed_dirty_generation=target.observed_dirty_generation,
                )
            )
            return target

    async def _process_target(
        self, assignment: ArtifactProcessingWorkAssignment, target: TopicMemoryProcessingTarget
    ) -> ArtifactProcessingWorkerCompletion:
        did_work = False
        while True:
            async with self._database.transaction() as connection:
                cursor = await self._cursors.load(connection, assignment.scope_id, assignment.binding_name)
                state = SourceCursor() if cursor is None else cursor.cursor
                source_after = state.sequence
                if source_after >= target.source_through:
                    await lock_source_head(connection, assignment.scope_id)
                    await self._require_claim(connection, assignment)
                    await require_processing_enabled(connection, assignment.scope_id, for_update=True)
                    if self._commit_authorizer is not None:
                        await self._commit_authorizer(connection, assignment.scope_id, ())
                    # Acknowledging validates the claim, after the Source head and the target are locked.
                    await self._finish_target(connection, assignment, target)
                    return ArtifactProcessingWorkerCompletion(noop=not did_work)
                # Nothing else is locked here. Stop before selecting a window and calling a model for a
                # Scope that another invocation has taken.
                await self._require_claim(connection, assignment)
                origin = await self._cursors.select_window(
                    connection,
                    assignment.scope_id,
                    state,
                    sources=self._selector.sources,
                    binding_name=assignment.binding_name,
                    head=target.source_through,
                    limit=self._source_window_limit,
                    enabled=self._independent_cursors,
                )
            generation = None if cursor is None else cursor.generation
            if origin and (not origin.positions or (origin.attempts and origin.cursor.through > state.through)):
                # Resume sparse suffixes, or drain newly registered work before retrying.
                if origin.cursor == state:
                    raise TopicMemoryGenerationError("invalid_window")
                await self._checkpoint(assignment, target, generation, origin.cursor)
                continue
            result, final = await self._process_window(assignment, target, source_after, generation, origin)
            did_work = did_work or not result.noop
            if result.outcome is not ArtifactProcessingWorkerOutcome.SUCCEEDED:
                return result
            if final:
                return replace(result, noop=not did_work)

    async def _process_window(
        self,
        assignment: ArtifactProcessingWorkAssignment,
        target: TopicMemoryProcessingTarget,
        source_after: int,
        generation: int | None,
        origin: OriginWindow | None,
    ) -> tuple[ArtifactProcessingWorkerCompletion, bool]:
        through = target.source_through
        if origin is None:
            ceiling = min(through, source_after + self._source_window_limit)
            through = await self._selector.select(assignment.scope_id, source_after, ceiling)
            if not isinstance(through, int) or isinstance(through, bool) or not source_after < through <= ceiling:
                raise TopicMemoryGenerationError("invalid_window")
        try:
            if origin is not None:
                origin = await self._selector.select_origin(assignment.scope_id, origin)
                through = origin.positions[-1]
            window = TopicMemoryWindowAssignment(
                binding_name=assignment.binding_name,
                scope_id=assignment.scope_id,
                source_after=source_after,
                source_through=through,
                wave_target=target.source_through,
                claimed_flush_generation=target.captured_flush_generation,
                cursor_generation=generation,
                origin=origin,
                wave_kind=ArtifactProcessingWaveKind.EXPLICIT,
                worker_id=assignment.worker_id,
            )
            # The batch containing the last position may still leave holes in the snapshot.
            final = window.next_cursor.sequence == target.source_through

            async def commit(connection: AsyncConnection) -> None:
                if final:
                    await self._finish_target(connection, assignment, target)
                else:
                    await self._require_target(connection, assignment, target)

            return await self._processor.process(window, commit_hook=commit), final
        except (
            TopicMemoryGenerationError,
            InvalidInferenceOutputError,
            InferenceTimeoutError,
            InferenceBudgetExceededError,
        ) as error:
            action = "retry" if isinstance(error, TopicMemoryGenerationError) else origin_retry(error)
            if origin is not None and action:
                await self._checkpoint(assignment, target, generation, origin, shrink=action == "shrink")
            raise

    async def _checkpoint(
        self,
        assignment: ArtifactProcessingWorkAssignment,
        target: TopicMemoryProcessingTarget,
        generation: int | None,
        state: SourceCursor | OriginWindow,
        *,
        shrink: bool = False,
    ) -> None:
        async with self._database.transaction() as connection:
            await lock_source_head(connection, assignment.scope_id)
            await self._require_claim(connection, assignment)
            await require_processing_enabled(connection, assignment.scope_id, for_update=True)
            await self._require_target(connection, assignment, target)
            if isinstance(state, OriginWindow):
                # The supervisor owns invocation backoff. Freeze the failed prefix behind fresh
                # work, retaining its Topic budget while other origins consume positions.
                state = state.park(await cursor_time(connection), shrink=shrink and len(state.positions) > 1)
            await self._cursors.save(
                connection, assignment.scope_id, assignment.binding_name, state, expected_generation=generation
            )

    async def _finish_target(
        self,
        connection: AsyncConnection,
        assignment: ArtifactProcessingWorkAssignment,
        target: TopicMemoryProcessingTarget,
    ) -> None:
        await self._require_target(connection, assignment, target)
        cursor = await self._cursors.load(connection, assignment.scope_id, assignment.binding_name, for_update=True)
        position = 0 if cursor is None else cursor.cursor.sequence
        if position < target.source_through:
            raise TopicMemoryGenerationError("incomplete_target")
        pending = await self._pending.mark_flush_handled(
            connection, assignment.scope_id, assignment.binding_name, target.captured_flush_generation
        )
        covered = pending is None or (
            pending.source_through <= target.source_through
            and pending.flush_generation <= target.captured_flush_generation
        )
        if target.source_through > 0:
            await self._pending.delete_if_covered(
                connection,
                assignment.scope_id,
                assignment.binding_name,
                cursor=position,
                source_through_limit=target.source_through,
            )
        # An invocation first retires a target left by an earlier request and then works on its own.
        # Only acknowledging its own request ends its claim.
        last = target.target_request_generation >= assignment.claimed_request_generation
        if not last:
            await self._require_claim(connection, assignment)
        await self._intents.acknowledge(
            connection,
            assignment.scope_id,
            assignment.binding_name,
            target.target_request_generation,
            clean_generation=target.observed_dirty_generation
            if covered and await self._head(connection, assignment.scope_id) <= target.source_through
            else None,
            claim_token=assignment.worker_id if last else None,
        )
        result = await connection.execute(
            delete(TOPIC_MEMORY_PROCESSING_TARGETS_TABLE).where(*self._target_key(assignment, target))
        )
        if result.rowcount != 1:
            raise GenerationConflictError(assignment.binding_name, target.target_request_generation, None)

    async def _require_claim(self, connection: AsyncConnection, assignment: ArtifactProcessingWorkAssignment):
        return await self._intents.require_claim(
            connection, assignment.scope_id, assignment.binding_name, assignment.worker_id
        )

    async def _require_target(
        self,
        connection: AsyncConnection,
        assignment: ArtifactProcessingWorkAssignment,
        target: TopicMemoryProcessingTarget,
    ) -> None:
        current = await connection.scalar(
            select(TOPIC_MEMORY_PROCESSING_TARGETS_TABLE.c.target_request_generation)
            .where(*self._target_key(assignment, target))
            .with_for_update()
        )
        if current is None:
            raise GenerationConflictError(assignment.binding_name, target.target_request_generation, None)

    @staticmethod
    def _target_key(assignment: ArtifactProcessingWorkAssignment, target: TopicMemoryProcessingTarget):
        table = TOPIC_MEMORY_PROCESSING_TARGETS_TABLE
        return (
            table.c.binding_name == assignment.binding_name,
            table.c.scope_id == assignment.scope_id,
            table.c.target_request_generation == target.target_request_generation,
            table.c.source_through == target.source_through,
            table.c.captured_flush_generation == target.captured_flush_generation,
            table.c.observed_dirty_generation == target.observed_dirty_generation,
        )

    @staticmethod
    async def _head(connection: AsyncConnection, scope_id: str) -> int:
        # A locking read observes commits made before the lock under MySQL's
        # repeatable-read isolation as well as SQLite's transaction semantics.
        return int(
            await connection.scalar(
                select(SOURCE_JOURNAL_HEADS_TABLE.c.position)
                .where(SOURCE_JOURNAL_HEADS_TABLE.c.scope_id == scope_id)
                .with_for_update()
            )
            or 0
        )


__all__ = ["TopicMemoryProcessingTarget", "TopicMemoryScopeProcessor", "topic_memory_processing_block"]
