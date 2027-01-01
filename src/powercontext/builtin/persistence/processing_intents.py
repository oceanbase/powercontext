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

"""Coalesced Scope invocation intents, independent of domain input progress.

Every mutation joins the caller's transaction. Domain callers publish input and
dirty/requested together; Supervisor callers must first validate their fence.
Rows are retained after completion so neither generations nor sequence IDs are
reused. Queue state and retry history are deliberately absent.

``is_requested`` and ``is_dirty`` mirror ``requested > handled`` and
``dirty > clean``. Each is written by the statement that changes its counters,
so discovery and backlog counts can read an index range.

``claim_token`` names the one invocation allowed to commit for the row and
``last_report`` holds its last failure or block. Every assignment to
``last_report``, including a clear, advances ``report_generation``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import ColumnElement, and_, bindparam, case, false, func, insert, or_, select, true, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.memory.canonical import canonical_json
from powercontext.builtin.persistence.errors import (
    ArtifactProcessingClaimLostError,
    InvalidRepositoryArgumentError,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_INTENTS_TABLE,
    ARTIFACT_PROCESSING_SEQUENCES_TABLE,
)
from powercontext.limits import MAX_BINDING_NAME_LENGTH, MAX_SCOPE_ID_LENGTH

_DIRTY_SCOPE_BATCH_SIZE = 256
_DIRTY_BINDING_SELECTION = select(ARTIFACT_PROCESSING_INTENTS_TABLE.c.binding_name).where(
    ARTIFACT_PROCESSING_INTENTS_TABLE.c.scope_id == bindparam("requested_scope_id"),
    ARTIFACT_PROCESSING_INTENTS_TABLE.c.binding_name.in_(bindparam("binding_names", expanding=True)),
)
_DIRTY_BINDING_ADVANCE = (
    update(ARTIFACT_PROCESSING_INTENTS_TABLE)
    .where(
        ARTIFACT_PROCESSING_INTENTS_TABLE.c.scope_id == bindparam("requested_scope_id"),
        ARTIFACT_PROCESSING_INTENTS_TABLE.c.binding_name.in_(bindparam("binding_names", expanding=True)),
    )
    # A positive increment always leaves dirty above clean.
    .values(
        dirty_generation=ARTIFACT_PROCESSING_INTENTS_TABLE.c.dirty_generation + bindparam("dirty_increment"),
        is_dirty=True,
    )
)


class StoredArtifactProcessingIntent(BaseModel):
    """One durable invocation counter and independent domain dirty counter."""

    binding_name: str
    scope_id: str
    pending_sequence: int
    dirty_generation: int
    clean_generation: int
    requested_generation: int
    handled_generation: int
    last_auto_scan_generation: int
    consecutive_dream_attempts: int = 0


# Reads name the counter columns only. Frozen migration validation loads intents on schemas that
# precede the markers, and no caller needs a marker that the counters already determine.
_INTENT_COLUMNS = tuple(
    ARTIFACT_PROCESSING_INTENTS_TABLE.c[name] for name in StoredArtifactProcessingIntent.model_fields
)


class FailureReport(BaseModel):
    """One real failure of an invocation, including a timeout and a missing completion."""

    model_config = ConfigDict(frozen=True)

    category: Literal["failure"] = "failure"
    version: Literal[1] = 1
    # Consecutive real failures, this one included.
    failures: int = Field(ge=1)
    # Naive UTC from the database clock.
    failed_at: datetime
    request_generation: int = Field(ge=0)
    error_code: str
    stage: str
    worker_id: str | None = None
    trace_id: str | None = None

    @property
    def reported_at(self) -> datetime:
        return self.failed_at


class BlockedReport(BaseModel):
    """A domain block found by the block check or by the processor."""

    model_config = ConfigDict(frozen=True)

    category: Literal["blocked"] = "blocked"
    version: Literal[1] = 1
    # Naive UTC from the database clock: when the block was last confirmed.
    blocked_at: datetime
    request_generation: int = Field(ge=0)
    block_code: str
    stage: str
    # The unresolved failure the block replaced. It stays visible while the Scope is blocked, and a
    # failure after the block continues from its count.
    failure: FailureReport | None = None

    @property
    def reported_at(self) -> datetime:
        return self.blocked_at

    @property
    def failures(self) -> int:
        return 0 if self.failure is None else self.failure.failures


# ``category`` selects the structure and ``version`` is the version of that structure. A field that
# readers may ignore is added without a new version, so unknown fields are accepted and dropped.
ProcessingReport = Annotated[FailureReport | BlockedReport, Field(discriminator="category")]
_REPORT = TypeAdapter(ProcessingReport)


class StoredProcessingSchedule(BaseModel):
    """The columns that decide whether and when one intent may run."""

    model_config = ConfigDict(frozen=True)

    binding_name: str
    scope_id: str
    pending_sequence: int
    requested_generation: int
    handled_generation: int
    claim_token: str | None
    claim_expires_at: datetime | None
    report: ProcessingReport | None
    report_generation: int


# Frozen migration validation never calls the methods that read these columns.
_SCHEDULE_COLUMNS = tuple(
    ARTIFACT_PROCESSING_INTENTS_TABLE.c[name]
    for name in (
        "binding_name",
        "scope_id",
        "pending_sequence",
        "requested_generation",
        "handled_generation",
        "claim_token",
        "claim_expires_at",
        "last_report",
        "report_generation",
    )
)


def stored_schedule(row: Mapping[str, object]) -> StoredProcessingSchedule:
    """Read the scheduling columns out of a whole intent row."""

    return _schedule({column.name: row[column.name] for column in _SCHEDULE_COLUMNS})


def _schedule(row: dict[str, object]) -> StoredProcessingSchedule:
    payload = row.pop("last_report")
    report = None
    if payload is not None:
        try:
            report = _REPORT.validate_json(cast(bytes, payload))
        except ValidationError:
            # A category or version this node does not know, such as one written by a newer node, counts as no
            # report: the Scope may run without backoff, and one unreadable row cannot stop a scan.
            report = None
    return StoredProcessingSchedule.model_validate({**row, "report": report})


class PendingInvocationObservation(BaseModel):
    """Global pending Scope count and the database snapshot time in naive UTC."""

    model_config = ConfigDict(frozen=True)

    pending_count: int
    observed_at: datetime


class ArtifactProcessingIntentRepository:
    """Persist intent counters using caller-owned short transactions."""

    async def load(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding_name: str,
        /,
        *,
        for_update: bool = False,
    ) -> StoredArtifactProcessingIntent | None:
        _require_key(scope_id, binding_name)
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        condition = (table.c.scope_id == scope_id) & (table.c.binding_name == binding_name)
        if for_update:
            await _open_sqlite_write(connection, condition)
        statement = select(*_INTENT_COLUMNS).where(condition)
        if for_update:
            statement = statement.with_for_update()
        row = (await connection.execute(statement)).mappings().one_or_none()
        return None if row is None else StoredArtifactProcessingIntent.model_validate(dict(row))

    async def ensure(
        self, connection: AsyncConnection, scope_id: str, binding_name: str, /
    ) -> StoredArtifactProcessingIntent:
        """Register a stable sequence without accepting or marking any work."""

        current = await self.load(connection, scope_id, binding_name)
        if current is not None:
            return current
        sequence = ARTIFACT_PROCESSING_SEQUENCES_TABLE
        if connection.dialect.name == "sqlite":
            seed = sqlite_insert(sequence).values(singleton=1, sequence=0).on_conflict_do_nothing()
        elif connection.dialect.name == "mysql":
            seed = mysql_insert(sequence).values(singleton=1, sequence=0)
            seed = seed.on_duplicate_key_update(sequence=sequence.c.sequence)
        else:
            raise InvalidRepositoryArgumentError("dialect", "processing intents require SQLite or MySQL")
        await connection.execute(seed)
        # Serialize first registrations across bindings. Recheck using a current
        # locked read after waiting, including under MySQL repeatable read.
        await connection.execute(update(sequence).where(sequence.c.singleton == 1).values(sequence=sequence.c.sequence))
        current = await self.load(connection, scope_id, binding_name, for_update=True)
        if current is not None:
            return current
        await connection.execute(
            update(sequence).where(sequence.c.singleton == 1).values(sequence=sequence.c.sequence + 1)
        )
        allocated = int(
            cast(int, await connection.scalar(select(sequence.c.sequence).where(sequence.c.singleton == 1)))
        )
        await connection.execute(
            insert(ARTIFACT_PROCESSING_INTENTS_TABLE).values(
                binding_name=binding_name, scope_id=scope_id, pending_sequence=allocated
            )
        )
        return cast(StoredArtifactProcessingIntent, await self.load(connection, scope_id, binding_name))

    async def mark_dirty(
        self, connection: AsyncConnection, scope_id: str, binding_name: str, /
    ) -> StoredArtifactProcessingIntent:
        await self.mark_dirty_many(connection, scope_id, (binding_name,))
        return cast(
            StoredArtifactProcessingIntent, await self.load(connection, scope_id, binding_name, for_update=True)
        )

    async def mark_dirty_many(
        self, connection: AsyncConnection, scope_id: str, binding_names: Sequence[str], /, *, increment: int = 1
    ) -> None:
        """Advance each distinct binding for one or more committed inputs."""

        names = tuple(dict.fromkeys(binding_names))
        if not names:
            return
        if not isinstance(increment, int) or isinstance(increment, bool) or increment < 1:
            raise InvalidRepositoryArgumentError("increment", "must be a positive integer")
        for name in names:
            _require_key(scope_id, name)
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        selection = {"requested_scope_id": scope_id, "binding_names": names}
        existing = set((await connection.execute(_DIRTY_BINDING_SELECTION, selection)).scalars())
        if len(existing) != len(names):
            sequence = ARTIFACT_PROCESSING_SEQUENCES_TABLE
            if connection.dialect.name == "sqlite":
                seed = sqlite_insert(sequence).values(singleton=1, sequence=0).on_conflict_do_nothing()
            elif connection.dialect.name == "mysql":
                seed = mysql_insert(sequence).values(singleton=1, sequence=0)
                seed = seed.on_duplicate_key_update(sequence=sequence.c.sequence)
            else:
                raise InvalidRepositoryArgumentError("dialect", "processing intents require SQLite or MySQL")
            await connection.execute(seed)
            # The upsert starts the SQLite write. Take a current read of
            # the global allocator and recheck names after any concurrent registration.
            current = await connection.scalar(
                select(sequence.c.sequence).where(sequence.c.singleton == 1).with_for_update()
            )
            existing = set((await connection.execute(_DIRTY_BINDING_SELECTION.with_for_update(), selection)).scalars())
            missing = tuple(name for name in names if name not in existing)
            if missing:
                previous = int(cast(int, current))
                await connection.execute(
                    update(sequence).where(sequence.c.singleton == 1).values(sequence=previous + len(missing))
                )
                await connection.execute(
                    insert(table),
                    [
                        {
                            "binding_name": name,
                            "scope_id": scope_id,
                            "pending_sequence": previous + offset,
                            "dirty_generation": increment,
                            "is_dirty": True,
                        }
                        for offset, name in enumerate(missing, start=1)
                    ],
                )
                if not existing:
                    return
                selection["binding_names"] = tuple(sorted(existing))
        await connection.execute(
            _DIRTY_BINDING_ADVANCE,
            {**selection, "dirty_increment": increment},
        )

    async def mark_dirty_scopes(
        self, connection: AsyncConnection, scope_ids: Sequence[str], binding_names: Sequence[str], /
    ) -> None:
        """Invalidate one input across its origin and consumers in primary key order."""
        scopes = sorted(set(scope_ids))
        names = sorted(set(binding_names))
        if len(scopes) == 1:
            await self.mark_dirty_many(connection, scopes[0], names)
            return
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        for name in names:
            for start in range(0, len(scopes), _DIRTY_SCOPE_BATCH_SIZE):
                batch = scopes[start : start + _DIRTY_SCOPE_BATCH_SIZE]
                for scope in batch:
                    _require_key(scope, name)
                where = (table.c.binding_name == name) & table.c.scope_id.in_(batch)
                existing = set(await connection.scalars(select(table.c.scope_id).where(where)))
                # Delivery normally registered every binding. Restored or
                # earlier records can still need their first stable sequence.
                for scope in batch:
                    if scope not in existing:
                        await self.ensure(connection, scope, name)
                await connection.execute(
                    update(table).where(where).values(dirty_generation=table.c.dirty_generation + 1, is_dirty=True)
                )

    async def request(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding_name: str,
        /,
    ) -> StoredArtifactProcessingIntent:
        """Accept an invocation in the caller's transaction."""

        await self.ensure(connection, scope_id, binding_name)
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        await connection.execute(
            update(table)
            .where(table.c.scope_id == scope_id, table.c.binding_name == binding_name)
            # Handled never exceeds the previous requested value, so the row is pending afterwards.
            .values(requested_generation=table.c.requested_generation + 1, is_requested=True)
        )
        current = cast(
            StoredArtifactProcessingIntent, await self.load(connection, scope_id, binding_name, for_update=True)
        )
        return current

    async def acknowledge(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding_name: str,
        generation: int,
        /,
        *,
        clean_generation: int | None = None,
        dream: bool = False,
        request_next: bool = False,
        claim_token: str | None = None,
    ) -> StoredArtifactProcessingIntent:
        """Acknowledge an invocation; with ``claim_token``, as its holder, ending the claim and its report."""

        _require_nonnegative("generation", generation)
        if claim_token is None:
            current = await self.load(connection, scope_id, binding_name, for_update=True)
        else:
            current = await self.require_claim(connection, scope_id, binding_name, claim_token)
        if current is None or generation > current.requested_generation:
            raise InvalidRepositoryArgumentError("generation", "cannot acknowledge an unaccepted invocation")
        if generation <= current.handled_generation:
            return current
        clean = current.clean_generation
        if clean_generation is not None:
            _require_nonnegative("clean_generation", clean_generation)
            if clean_generation > current.dirty_generation:
                raise InvalidRepositoryArgumentError("clean_generation", "cannot acknowledge unseen domain work")
            clean = max(clean, clean_generation)
        handled = max(current.handled_generation, generation)
        # Reuse an overlapping request or queue the next registered batch
        # in the same statement that retires this claim.
        requested = max(current.requested_generation, handled + 1) if request_next else current.requested_generation
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        await connection.execute(
            update(table)
            .where(table.c.scope_id == scope_id, table.c.binding_name == binding_name)
            .values(
                handled_generation=handled,
                clean_generation=clean,
                consecutive_dream_attempts=min(current.consecutive_dream_attempts + 1, 4) if dream else 0,
                # The row lock above keeps all four counters current for both markers.
                requested_generation=requested,
                is_requested=requested > handled,
                is_dirty=current.dirty_generation > clean,
                **(
                    {}
                    if claim_token is None
                    else {
                        "claim_token": None,
                        "claim_expires_at": None,
                        "last_report": None,
                        "report_generation": table.c.report_generation + 1,
                    }
                ),
            )
        )
        return cast(StoredArtifactProcessingIntent, await self.load(connection, scope_id, binding_name))

    async def schedule(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding_name: str,
        /,
        *,
        for_update: bool = False,
    ) -> StoredProcessingSchedule | None:
        _require_key(scope_id, binding_name)
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        condition = (table.c.scope_id == scope_id) & (table.c.binding_name == binding_name)
        if for_update:
            await _open_sqlite_write(connection, condition)
        statement = select(*_SCHEDULE_COLUMNS).where(condition)
        if for_update:
            statement = statement.with_for_update()
        row = (await connection.execute(statement)).mappings().one_or_none()
        return None if row is None else _schedule(dict(row))

    async def scan_schedule(
        self,
        connection: AsyncConnection,
        binding_name: str,
        /,
        *,
        after_sequence: int = 0,
        limit: int = 100,
        upper_sequence: int | None = None,
    ) -> tuple[StoredProcessingSchedule, ...]:
        """Page through the Scopes with an unhandled request, in sequence order, up to ``upper_sequence``."""

        _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)
        _require_nonnegative("after_sequence", after_sequence)
        if upper_sequence is not None:
            _require_nonnegative("upper_sequence", upper_sequence)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise InvalidRepositoryArgumentError("limit", "must be a positive integer")
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        rows = (
            await connection.execute(
                select(*_SCHEDULE_COLUMNS)
                .where(
                    table.c.binding_name == binding_name,
                    table.c.is_requested == true(),
                    table.c.pending_sequence > after_sequence,
                )
                .order_by(table.c.pending_sequence)
                .limit(limit)
            )
        ).mappings()
        # The upper bound is applied to the ordered page for the same reason as in ``scan``.
        return tuple(
            _schedule(dict(row))
            for row in rows
            if upper_sequence is None or cast(int, row["pending_sequence"]) <= upper_sequence
        )

    async def claim(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding_name: str,
        claim_token: str,
        expires_at: datetime,
        /,
    ) -> None:
        """Record the invocation that may commit for this row.

        The caller holds the row lock from ``schedule(for_update=True)`` and has
        decided that the row has an unhandled request and no unexpired claim.
        The report and its generation stay, so failures accumulate across attempts.
        """

        _require_key(scope_id, binding_name)
        _require_identifier("claim_token", claim_token, 36)
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        await connection.execute(
            update(table)
            .where(table.c.scope_id == scope_id, table.c.binding_name == binding_name)
            .values(claim_token=claim_token, claim_expires_at=expires_at)
        )

    async def require_claim(
        self, connection: AsyncConnection, scope_id: str, binding_name: str, claim_token: str, /
    ) -> StoredArtifactProcessingIntent:
        """Lock the row and return it if ``claim_token`` still holds it.

        Only the token is compared. A holder whose claim has expired but has not
        been replaced may still commit; a successor replaces the token first.
        """

        _require_key(scope_id, binding_name)
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        condition = (table.c.scope_id == scope_id) & (table.c.binding_name == binding_name)
        await _open_sqlite_write(connection, condition)
        row = (
            (await connection.execute(select(*_INTENT_COLUMNS, table.c.claim_token).where(condition).with_for_update()))
            .mappings()
            .one_or_none()
        )
        if row is None or row["claim_token"] != claim_token:
            raise ArtifactProcessingClaimLostError(binding_name, scope_id, claim_token)
        return StoredArtifactProcessingIntent.model_validate({
            name: row[name] for name in StoredArtifactProcessingIntent.model_fields
        })

    async def release(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding_name: str,
        claim_token: str,
        /,
        *,
        report: ProcessingReport | None = None,
    ) -> None:
        """End the holder's claim, storing ``report`` when the attempt failed or was blocked.

        Without a report the stored one and its generation are left as they are.
        """

        await self.require_claim(connection, scope_id, binding_name, claim_token)
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        values: dict[str, object] = {"claim_token": None, "claim_expires_at": None}
        if report is not None:
            values["last_report"] = canonical_json(report.model_dump(mode="json"))
            values["report_generation"] = table.c.report_generation + 1
        await connection.execute(
            update(table).where(table.c.scope_id == scope_id, table.c.binding_name == binding_name).values(**values)
        )

    async def lift_block(self, connection: AsyncConnection, scope_id: str, binding_name: str, /) -> None:
        """Lift a stored block for a manual disposition or an accepted Dream request, so the next scan puts the Scope.

        Nothing else lifts a block before its recheck time. A failure report is left to its own backoff, and so is
        the unresolved failure a block carries: it becomes the report again, with its count and failure time.
        """

        row = await self.schedule(connection, scope_id, binding_name, for_update=True)
        if row is None or row.report is None or row.report.category != "blocked":
            return
        failure = row.report.failure
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        await connection.execute(
            update(table)
            .where(table.c.scope_id == scope_id, table.c.binding_name == binding_name)
            .values(
                last_report=None if failure is None else canonical_json(failure.model_dump(mode="json")),
                report_generation=table.c.report_generation + 1,
            )
        )

    async def defer_claim(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding_name: str,
        claim_token: str,
        expires_at: datetime,
        /,
    ) -> None:
        """Keep the holder's claim until ``expires_at`` instead of ending it now.

        No node claims the row before then; the report and its generation stay as they are.
        """

        await self.require_claim(connection, scope_id, binding_name, claim_token)
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        await connection.execute(
            update(table)
            .where(table.c.scope_id == scope_id, table.c.binding_name == binding_name)
            .values(claim_expires_at=expires_at)
        )

    async def clear_claims(
        self, connection: AsyncConnection, binding_names: Sequence[str], /, *, plugin_bindings: bool = False
    ) -> int:
        """Drop every claim of these bindings, and of every plugin binding when asked.

        Claims exist only on rows with an unhandled request. A plugin binding is named ``plugin:<name>``.
        """

        for binding_name in binding_names:
            _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        result = await connection.execute(
            update(table)
            .where(
                or_(
                    table.c.binding_name.in_(binding_names) if binding_names else false(),
                    table.c.binding_name.startswith("plugin:") if plugin_bindings else false(),
                ),
                table.c.is_requested == true(),
                table.c.claim_token.is_not(None),
            )
            .values(claim_token=None, claim_expires_at=None)
        )
        return int(result.rowcount)

    async def pending_observation(
        self, connection: AsyncConnection, binding_name: str, /
    ) -> PendingInvocationObservation:
        """Count all pending Scopes, independently of discovery pages/capacity.

        Call in a consistent-snapshot transaction from background observation,
        never on scrape. The count reads this binding's pending range of the
        ``is_requested`` index.
        """

        from powercontext.builtin.persistence.supervision import database_utc_now

        _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)
        intents = ARTIFACT_PROCESSING_INTENTS_TABLE
        pending_count = await connection.scalar(
            select(func.count())
            .select_from(intents)
            .where(intents.c.binding_name == binding_name, intents.c.is_requested == true())
        )
        return PendingInvocationObservation(
            pending_count=int(pending_count or 0),
            observed_at=await database_utc_now(connection),
        )

    async def scan(
        self,
        connection: AsyncConnection,
        binding_name: str,
        /,
        *,
        after_sequence: int = 0,
        limit: int = 100,
        requested_only: bool = False,
        dirty_only: bool = False,
        upper_sequence: int | None = None,
    ) -> tuple[StoredArtifactProcessingIntent, ...]:
        _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)
        _require_nonnegative("after_sequence", after_sequence)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise InvalidRepositoryArgumentError("limit", "must be a positive integer")
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        statement = select(*_INTENT_COLUMNS).where(
            table.c.binding_name == binding_name, table.c.pending_sequence > after_sequence
        )
        if upper_sequence is not None:
            _require_nonnegative("upper_sequence", upper_sequence)
        if requested_only:
            statement = statement.where(table.c.is_requested == true())
        if dirty_only:
            statement = statement.where(table.c.is_dirty == true())
        rows = (await connection.execute(statement.order_by(table.c.pending_sequence).limit(limit))).mappings()
        intents = tuple(StoredArtifactProcessingIntent.model_validate(dict(row)) for row in rows)
        if upper_sequence is None:
            return intents
        # The upper bound is applied to the ordered page, not in SQL. Without statistics SQLite rates the
        # marker index and the (binding_name, pending_sequence) index equally once the sequence is bounded
        # on both sides, and with the latter it reads every row of the binding.
        return tuple(intent for intent in intents if intent.pending_sequence <= upper_sequence)

    async def max_sequence(self, connection: AsyncConnection, binding_name: str, /) -> int:
        _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        return int(
            await connection.scalar(
                select(func.max(table.c.pending_sequence)).where(table.c.binding_name == binding_name)
            )
            or 0
        )

    async def admit(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding_name: str,
        scan_generation: int,
        /,
    ) -> StoredArtifactProcessingIntent:
        """Admit one member of the current frozen scan and return its counters."""

        await self.admit_many(connection, (scope_id,), binding_name, scan_generation)
        return cast(
            StoredArtifactProcessingIntent, await self.load(connection, scope_id, binding_name, for_update=True)
        )

    async def admit_many(
        self,
        connection: AsyncConnection,
        scope_ids: Sequence[str],
        binding_name: str,
        scan_generation: int,
        /,
    ) -> None:
        """Admit one qualified page while the caller holds the Supervisor fence."""

        from powercontext.builtin.persistence.supervision import ArtifactProcessingBindingStateRepository

        members = tuple(dict.fromkeys(scope_ids))
        if not members:
            return
        _require_nonnegative("scan_generation", scan_generation)
        for scope_id in members:
            _require_key(scope_id, binding_name)
        state = await ArtifactProcessingBindingStateRepository().load(connection, binding_name, for_update=True)
        if state is None or not state.scan_in_progress or state.scan_generation != scan_generation:
            raise InvalidRepositoryArgumentError("scan_generation", "automatic scan is not current")

        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        page = and_(table.c.binding_name == binding_name, table.c.scope_id.in_(members))
        sequences = (await connection.scalars(select(table.c.pending_sequence).where(page).with_for_update())).all()
        if len(sequences) != len(members):
            raise InvalidRepositoryArgumentError("scope_id", "automatic member is not registered")
        if max(sequences) > (state.scan_upper_pending_sequence or 0):
            raise InvalidRepositoryArgumentError("scope_id", "automatic member is outside the frozen scan")

        # Workers may have acknowledged or received a request since discovery. Use the
        # locked counters and reuse any pending request, leaving claims and reports intact.
        dirty = table.c.dirty_generation > table.c.clean_generation
        requested = table.c.requested_generation
        handled = table.c.handled_generation
        await connection.execute(
            update(table)
            .where(page, table.c.last_auto_scan_generation < scan_generation)
            .values(
                requested_generation=case((and_(dirty, requested == handled), requested + 1), else_=requested),
                last_auto_scan_generation=scan_generation,
                # Valid before and after the assignment above (MySQL evaluates SET left to right).
                is_requested=or_(dirty, requested > handled),
            )
        )


async def _open_sqlite_write(connection: AsyncConnection, condition: ColumnElement[bool]) -> None:
    if connection.dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE. Even an unmatched UPDATE opens the
        # real write transaction before the read, protecting first inserts.
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        await connection.execute(update(table).where(condition).values(dirty_generation=table.c.dirty_generation))


def _require_key(scope_id: str, binding_name: str) -> None:
    _require_identifier("scope_id", scope_id, MAX_SCOPE_ID_LENGTH)
    _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)


def _require_identifier(field: str, value: str, limit: int) -> None:
    if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > limit:
        raise InvalidRepositoryArgumentError(field, "must be a non-empty trimmed identifier within the length limit")


def _require_nonnegative(field: str, value: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise InvalidRepositoryArgumentError(field, "must be a non-negative integer")


StoredIntent = StoredArtifactProcessingIntent

__all__ = [
    "ArtifactProcessingIntentRepository",
    "BlockedReport",
    "FailureReport",
    "PendingInvocationObservation",
    "ProcessingReport",
    "StoredArtifactProcessingIntent",
    "StoredIntent",
    "StoredProcessingSchedule",
    "stored_schedule",
]
