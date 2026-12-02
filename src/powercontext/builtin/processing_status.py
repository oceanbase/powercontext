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

"""Passive, Scope-bound projections of existing processing evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from sqlalchemy import Text, and_, cast, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts.search import ArtifactSearchExecutionContext
from powercontext.builtin.artifacts.profile.models import ProfilePolicy
from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING
from powercontext.builtin.dream.bindings import DREAM_OPERATIONS, FAMILY_DREAM_BINDINGS
from powercontext.builtin.dream.models import DreamCandidateRef, DreamOperation, DreamRecord, DreamRun, DreamStatus
from powercontext.builtin.persistence.codec import load_model, stored_bytes
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.errors import InvalidStoredColumnError, InvalidStoredPayloadError
from powercontext.builtin.persistence.memory_recovery import current_memory_block, memory_block_diagnostics
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.profile import ProfilePolicyRepository
from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository, database_utc_now
from powercontext.builtin.persistence.tables import (
    DREAM_RUNS_TABLE,
    SOURCE_JOURNAL_HEADS_TABLE,
    TOPIC_MEMORY_PROCESSING_TARGETS_TABLE,
    TOPIC_MEMORY_WORK_BLOCKS_TABLE,
)
from powercontext.builtin.persistence.topic_memory_budget import exhausted_reason, load_topic_memory_work_budget
from powercontext.builtin.processing_diagnostics import ProcessingDiagnostics, classify_block_code, classify_dream_code
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS
from powercontext.builtin.runtime.processing_observation import project_processing_observation
from powercontext.builtin.scope.errors import ScopeNotFoundError
from powercontext.builtin.scope.repository import ScopeRepository
from powercontext.builtin.sources import validate_scope_id
from powercontext.builtin.statistics.models import ProcessingObservation

if TYPE_CHECKING:
    from powercontext.builtin.runtime.application import BuiltinRuntime
    from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingSupervisors


class ProcessingStatusState(StrEnum):
    IDLE = "idle"
    PENDING = "pending"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ProcessingStatusProgress:
    source_cursor: int
    source_head: int
    target_source_through: int | None = None

    @property
    def pending_inputs(self) -> bool:
        return self.source_head > self.source_cursor

    @property
    def input_state(self) -> Literal["pending", "caught_up", "unavailable"]:
        if self.source_cursor > self.source_head:
            return "unavailable"
        return "pending" if self.pending_inputs else "caught_up"


@dataclass(frozen=True, slots=True)
class ProcessingStatusBlock:
    error_code: str
    source_after: int
    target_source_through: int
    attempts: int | None
    requests: int | None
    tokens: int | None
    block_id: str | None = None
    blocked_at: datetime | None = None
    source_through: int | None = None
    budget_source_through: int | None = None
    diagnostics: ProcessingDiagnostics | None = None
    last_error_code: str | None = None

    @property
    def persisted(self) -> bool:
        return self.block_id is not None


@dataclass(frozen=True, slots=True)
class DreamOperationStatus:
    run_id: str
    operation: DreamOperation
    status: DreamStatus
    outcome: Literal["proposed", "no_change", "needs_evidence"] | None
    accepted_at: datetime
    completed_at: datetime | None
    candidate: DreamCandidateRef | None
    diagnostics: ProcessingDiagnostics | None = None


@dataclass(frozen=True, slots=True)
class ArtifactProcessingStatus:
    family: str
    scope_id: str
    state: ProcessingStatusState
    observed_at: datetime
    source_consumption_applicable: bool
    progress: ProcessingStatusProgress | None = None
    invocation: ProcessingObservation | None = None
    executor: ProcessingObservation | None = None
    block: ProcessingStatusBlock | None = None
    dream_operations: tuple[DreamOperationStatus, ...] = ()
    dream_pending: bool | None = None
    unavailable_reason: Literal["family_not_supported", "dream_query_failed"] | None = None
    evidence_origin: Literal["durable"] = "durable"
    binding: str | None = None


_SOURCE_FAMILIES = frozenset({"memory", "experience", "profile", "topic-memory"})


@dataclass(frozen=True, slots=True)
class SourceConsumptionStatus:
    """Source progress and invocation evidence, independent of publication and Dream."""

    scope_id: str
    family: str
    binding: str
    observed_at: datetime
    progress: ProcessingStatusProgress
    invocation: ProcessingObservation | None
    configured: bool | None
    profile_policy: ProfilePolicy | None = None
    executor: ProcessingObservation | None = None

    @property
    def processing_family(self) -> str:
        return "memory" if self.family == "atomic-memory" else self.family

    @property
    def input_state(self) -> Literal["pending", "caught_up", "unavailable"]:
        return self.progress.input_state


def _dream_dispatch_source(dialect: str):
    if dialect == "sqlite":
        # SQLAlchemy's SQLite compiler omits table hints.
        return (
            text("SELECT * FROM pc_dream_runs INDEXED BY ix_pc_dream_dispatch").columns(*DREAM_RUNS_TABLE.c).subquery()
        )
    return DREAM_RUNS_TABLE


def _with_dream_dispatch_hint(statement, dialect: str):
    if dialect == "mysql":
        return statement.with_hint(DREAM_RUNS_TABLE, "FORCE INDEX (ix_pc_dream_dispatch)", dialect_name="mysql")
    return statement


def _local_observations(
    supervisors: ArtifactProcessingSupervisors | None, scope_id: str
) -> tuple[ProcessingObservation, ...]:
    if supervisors is None:
        return ()
    try:
        return supervisors.observe_scope(scope_id)
    except Exception:
        # Local sampling cannot invalidate evidence from the database snapshot.
        return ()


class ProcessingStatusInspector:
    async def source_consumption(
        self,
        connection: AsyncConnection,
        scope_id: str,
        family: str,
        /,
        *,
        configured: bool | None = None,
        supervisors: ArtifactProcessingSupervisors | None = None,
    ) -> SourceConsumptionStatus:
        """Read one binding in the caller's authorized, consistent snapshot.

        Topic pending/flush and recovery records do not govern these three paths.
        Missing cursors use the processors' initial position; absent intents stay absent.
        Unlike the composite status(), this projection reads Profile policy and
        requires a fresh, exact executor sample without letting sampling failure
        invalidate durable evidence. Both projections reuse the cursor reader and
        retained-intent interpretation.
        """
        scope_id = validate_scope_id(scope_id)
        processing_family = "memory" if family == "atomic-memory" else family
        if processing_family not in {"memory", "profile", "experience"}:
            raise ValueError("Source consumption requires Memory, Profile or Experience")  # noqa: TRY003
        if await ScopeRepository().get(connection, scope_id) is None:
            raise ScopeNotFoundError(scope_id)
        binding = FAMILY_BINDINGS[processing_family]
        observed_at = datetime.now(UTC)
        progress = await self._source_progress(connection, scope_id, binding)
        intent = await ArtifactProcessingIntentRepository().load(connection, scope_id, binding)
        policy = await ProfilePolicyRepository().get(connection, scope_id) if processing_family == "profile" else None
        sampled_at = datetime.now(UTC)
        executor = next(
            (
                row
                for row in _local_observations(supervisors, scope_id)
                if row.binding == binding
                and row.family == processing_family
                and row.scheduler_observed
                and sampled_at - timedelta(seconds=5) <= row.observed_at <= datetime.now(UTC)
            ),
            None,
        )
        return SourceConsumptionStatus(
            scope_id=scope_id,
            family="atomic-memory" if processing_family == "memory" else processing_family,
            binding=binding,
            observed_at=observed_at,
            progress=progress,
            invocation=None
            if intent is None
            else project_processing_observation(intent.model_dump(), processing_family, observed_at),
            configured=configured,
            profile_policy=policy,
            executor=executor,
        )

    async def status(
        self,
        connection: AsyncConnection,
        scope_id: str,
        family: str,
        /,
        *,
        supervisors: ArtifactProcessingSupervisors | None = None,
        lease_time_floor: datetime | None = None,
        include_dream: bool = True,
    ) -> ArtifactProcessingStatus:
        scope_id = validate_scope_id(scope_id)
        now = datetime.now(UTC)
        if await ScopeRepository().get(connection, scope_id) is None:
            raise ScopeNotFoundError(scope_id)
        processing_family = "memory" if family == "atomic-memory" else family
        source_family = processing_family in _SOURCE_FAMILIES
        binding = (
            TOPIC_MEMORY_SOURCE_WINDOW_BINDING
            if processing_family == "topic-memory"
            else FAMILY_BINDINGS.get(processing_family)
        )
        if binding is None:
            return ArtifactProcessingStatus(
                family,
                scope_id,
                ProcessingStatusState.UNKNOWN,
                now,
                False,
                unavailable_reason="family_not_supported",
            )
        intent = await ArtifactProcessingIntentRepository().load(connection, scope_id, binding)
        invocation = (
            None if intent is None else project_processing_observation(intent.model_dump(), processing_family, now)
        )
        progress = await self._source_progress(connection, scope_id, binding) if source_family else None
        block = (
            await self._topic_block(connection, scope_id, binding, progress, lease_time_floor)
            if processing_family == "topic-memory" and progress is not None
            else None
        )
        if processing_family == "memory" and progress is not None:
            memory_block = await current_memory_block(connection, scope_id, binding)
            if memory_block is not None:
                block = ProcessingStatusBlock(
                    error_code=memory_block.error_code,
                    source_after=memory_block.source_after,
                    source_through=memory_block.source_through,
                    target_source_through=memory_block.source_through,
                    attempts=None,
                    requests=None,
                    tokens=None,
                    block_id=memory_block.block_id,
                    blocked_at=memory_block.blocked_at,
                    diagnostics=memory_block_diagnostics(memory_block),
                )
        runs: tuple[DreamOperationStatus, ...] = ()
        pending: bool | None = None
        unavailable = None
        if include_dream:
            try:
                runs, pending = await self._dream_status(connection, scope_id, processing_family)
            except (SQLAlchemyError, InvalidStoredColumnError, InvalidStoredPayloadError):
                unavailable = "dream_query_failed"
        executor = next(
            (
                row
                for row in _local_observations(supervisors, scope_id)
                if row.binding == binding and row.family == processing_family
            ),
            None,
        )
        has_work = (
            (progress is not None and (progress.pending_inputs or progress.target_source_through is not None))
            or (invocation is not None and invocation.state in {"pending", "dirty"})
            or pending is True
        )
        state = ProcessingStatusState.PENDING if has_work else ProcessingStatusState.IDLE
        if not has_work and (
            unavailable is not None or (progress is not None and progress.input_state == "unavailable")
        ):
            state = ProcessingStatusState.UNKNOWN
        if block is not None and pending is not True:
            state = ProcessingStatusState.BLOCKED
        return ArtifactProcessingStatus(
            family=family,
            binding=binding,
            scope_id=scope_id,
            state=state,
            observed_at=now,
            source_consumption_applicable=source_family,
            progress=progress,
            invocation=invocation,
            executor=executor,
            block=block,
            dream_operations=runs,
            dream_pending=pending,
            unavailable_reason=unavailable,
        )

    async def _source_progress(
        self, connection: AsyncConnection, scope_id: str, binding: str
    ) -> ProcessingStatusProgress:
        cursor = await SourceCursorRepository().load(connection, scope_id, binding)
        head = await connection.scalar(
            select(SOURCE_JOURNAL_HEADS_TABLE.c.position).where(SOURCE_JOURNAL_HEADS_TABLE.c.scope_id == scope_id)
        )
        target = None
        if binding == TOPIC_MEMORY_SOURCE_WINDOW_BINDING:
            target = await connection.scalar(
                select(TOPIC_MEMORY_PROCESSING_TARGETS_TABLE.c.source_through).where(
                    TOPIC_MEMORY_PROCESSING_TARGETS_TABLE.c.scope_id == scope_id,
                    TOPIC_MEMORY_PROCESSING_TARGETS_TABLE.c.binding_name == binding,
                )
            )
        return ProcessingStatusProgress(0 if cursor is None else cursor.cursor.sequence, head or 0, target)

    async def _topic_block(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding: str,
        progress: ProcessingStatusProgress,
        lease_time_floor: datetime | None,
    ) -> ProcessingStatusBlock | None:
        after = progress.source_cursor
        through = progress.source_head if progress.target_source_through is None else progress.target_source_through
        budget = await load_topic_memory_work_budget(connection, scope_id, binding, after)
        if through <= after or budget is None or not (reason := exhausted_reason(budget)):
            return None
        table = TOPIC_MEMORY_WORK_BLOCKS_TABLE
        row = (
            (
                await connection.execute(
                    select(table)
                    .where(
                        table.c.scope_id == scope_id,
                        table.c.binding_name == binding,
                        table.c.source_after == after,
                        table.c.attempt_id == budget["attempt_id"],
                        table.c.retried_at.is_(None),
                    )
                    .limit(1)
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is not None:
            return ProcessingStatusBlock(
                error_code=row["error_code"],
                source_after=after,
                target_source_through=row["target_source_through"],
                attempts=row["attempts"],
                requests=row["requests"],
                tokens=row["tokens"],
                block_id=row["block_id"],
                blocked_at=row["blocked_at"].replace(tzinfo=UTC),
                source_through=row["source_through"],
                budget_source_through=row["budget_source_through"],
                diagnostics=classify_block_code("topic_memory", row["error_code"]),
                last_error_code=row["last_error_code"],
            )
        if budget["started_at"] is not None and budget["finished_at"] is None:
            group = budget["supervisor_group"]
            if group is None:
                return None
            lease = await ArtifactProcessingLeaseRepository().load(connection, group)
            if (
                lease is not None
                and lease.holder_id == budget["holder_id"]
                and lease.supervisor_generation == budget["supervisor_generation"]
                and (
                    lease.lease_expires_at is None
                    or lease_time_floor is None
                    or lease.lease_expires_at > lease_time_floor
                )
            ):
                return None
        return ProcessingStatusBlock(
            error_code=reason,
            source_after=after,
            target_source_through=through,
            attempts=budget["attempts"],
            requests=budget["requests"],
            tokens=budget["tokens"],
            source_through=budget["attempt_source_through"],
            budget_source_through=budget["source_through"],
            diagnostics=classify_block_code("topic_memory", reason),
        )

    async def _dream_status(
        self, connection: AsyncConnection, scope_id: str, family: str
    ) -> tuple[tuple[DreamOperationStatus, ...], bool]:
        dream_family = "atomic-memory" if family == "memory" else family
        binding = FAMILY_DREAM_BINDINGS[dream_family]
        operations = [
            spec.operation for spec in DREAM_OPERATIONS if spec.binding == binding or spec.operation == "revise_tags"
        ]
        table = DREAM_RUNS_TABLE
        dialect = connection.dialect.name
        mysql = dialect == "mysql"
        dispatch_source = _dream_dispatch_source(dialect)

        def matches(rows):
            target = func.json_extract(cast(rows.c.payload, Text), "$.request.tag_target.target.family")
            if mysql:
                target = func.json_unquote(target)
            return and_(
                rows.c.scope_id == scope_id,
                rows.c.operation.in_(operations),
                or_(rows.c.operation != "revise_tags", target == dream_family),
            )

        # Dense histories can be answered from a short chronological prefix. Cap the prefix
        # so unrelated tag revisions do not trigger repeated scans of the entire Scope.
        window = 32
        candidates = _with_dream_dispatch_hint(
            select(dispatch_source.c.operation).where(
                dispatch_source.c.scope_id == scope_id, dispatch_source.c.operation.in_(operations)
            ),
            dialect,
        )
        while True:
            recent = (
                select(table)
                .where(table.c.scope_id == scope_id)
                .order_by(table.c.accepted_at.desc(), table.c.run_id.desc())
                .limit(window)
                .subquery()
            )
            payloads = (
                await connection.scalars(
                    select(recent.c.payload)
                    .where(matches(recent))
                    .order_by(recent.c.accepted_at.desc(), recent.c.run_id.desc())
                    .limit(10)
                )
            ).all()
            if len(payloads) == 10:
                break
            remaining = select(table.c.run_id).where(table.c.scope_id == scope_id).offset(window).limit(1)
            if await connection.scalar(remaining) is None:
                break
            if window < 256 and await connection.scalar(candidates.offset(window).limit(1)) is not None:
                window *= 2
                continue
            # For sparse families rank keys from matching operations before fetching full records.
            latest = _with_dream_dispatch_hint(
                select(dispatch_source.c.run_id, dispatch_source.c.accepted_at)
                .where(matches(dispatch_source))
                .order_by(dispatch_source.c.accepted_at.desc(), dispatch_source.c.run_id.desc())
                .limit(10),
                dialect,
            ).subquery()
            payloads = (
                await connection.scalars(
                    select(table.c.payload)
                    .select_from(
                        latest.join(table, and_(table.c.scope_id == scope_id, table.c.run_id == latest.c.run_id))
                    )
                    .order_by(latest.c.accepted_at.desc(), latest.c.run_id.desc())
                )
            ).all()
            break
        runs: list[DreamOperationStatus] = []
        for payload in payloads:
            run: DreamRun = load_model(
                DreamRecord, stored_bytes(payload, column="dream"), kind="dream", name="record"
            ).run
            runs.append(
                DreamOperationStatus(
                    run_id=run.run_id,
                    operation=run.operation,
                    status=run.status,
                    outcome=run.outcome,
                    accepted_at=run.accepted_at,
                    completed_at=run.completed_at,
                    candidate=run.candidate,
                    diagnostics=classify_dream_code(run.error),
                )
            )
        pending = await connection.scalar(
            _with_dream_dispatch_hint(
                select(dispatch_source.c.run_id)
                .where(matches(dispatch_source), dispatch_source.c.status.in_(("queued", "running")))
                .limit(1),
                dialect,
            )
        )
        return tuple(runs), pending is not None


class ScopedProcessingStatusApplication:
    def __init__(self, runtime: BuiltinRuntime, scope_id: str) -> None:
        self._runtime = runtime
        self.scope_id = validate_scope_id(scope_id)

    async def status(
        self,
        family: str,
        /,
        *,
        include_dream: bool = True,
        context: ArtifactSearchExecutionContext | None = None,
    ) -> ArtifactProcessingStatus:
        """Inspect existing records; a supplied request context is authorized in the read snapshot.

        Source-only consumers exclude Dream work and history. Embedded callers
        without a request context retain responsibility for their own authorization.
        """
        async with self._runtime._operation():
            lease_time_floor = None
            if family == "topic-memory":
                # A snapshot's old lease must not be compared with a later clock after a concurrent renewal.
                async with self._runtime.primary_database.transaction() as connection:
                    lease_time_floor = await database_utc_now(connection)
            async with self._runtime.primary_database.transaction(consistent_snapshot=True) as connection:
                if context is not None:
                    if context.access is not None:
                        await context.access.require_scope_read(
                            context.principal, self.scope_id, connection=connection, context=context.audit
                        )
                    elif not context.trusted_local:
                        from powercontext.builtin.authz import AccessDeniedError

                        raise AccessDeniedError
                return await ProcessingStatusInspector().status(
                    connection,
                    self.scope_id,
                    family,
                    supervisors=self._runtime.artifact_processing_supervisor,
                    lease_time_floor=lease_time_floor,
                    include_dream=include_dream,
                )


class ProcessingStatusApplication:
    def __init__(self, runtime: BuiltinRuntime) -> None:
        self._runtime = runtime

    def for_scope(self, scope_id: str, /) -> ScopedProcessingStatusApplication:
        return ScopedProcessingStatusApplication(self._runtime, scope_id)


__all__ = [
    "ArtifactProcessingStatus",
    "DreamOperationStatus",
    "ProcessingStatusApplication",
    "ProcessingStatusBlock",
    "ProcessingStatusInspector",
    "ProcessingStatusProgress",
    "ProcessingStatusState",
    "ScopedProcessingStatusApplication",
]
