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
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import cast

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Connection, RowMapping, bindparam, func, insert, select, true, tuple_, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.database import SELECTION_BATCH_SIZE
from powercontext.builtin.persistence.errors import InvalidRepositoryArgumentError
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_BINDING_STATES_TABLE,
    ARTIFACT_PROCESSING_INTENTS_TABLE,
    ARTIFACT_PROCESSING_SEQUENCES_TABLE,
)
from powercontext.limits import MAX_BINDING_NAME_LENGTH, MAX_SCOPE_ID_LENGTH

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

_validation_read: ContextVar[Callable[[Connection, str, str], RowMapping | None] | None] = ContextVar(
    "processing_intent_validation_read", default=None
)


@contextmanager
def batch_intent_validation(connection: Connection) -> Iterator[None]:
    """Read ahead for the per-key checks in a single frozen readiness validator.

    The validator enumerates keys without an ORDER BY. Follow the usual
    covering index for each backend, but use only exact matches. A different
    scan order falls back to point reads. Only refill a fully consumed page
    so a miss cannot cause repeated range scans.
    """
    rows: dict[tuple[str, str], RowMapping] = {}
    after: tuple[str, int | str] | None = None

    def take(active: Connection, scope_id: str, binding_name: str) -> RowMapping | None:
        nonlocal after
        if active is not connection:
            return None
        if not rows:
            columns = ARTIFACT_PROCESSING_INTENTS_TABLE.c
            position = columns.scope_id if active.dialect.name == "sqlite" else columns.pending_sequence
            order = columns.binding_name, position
            statement = select(*_INTENT_COLUMNS).order_by(*order).limit(256)
            if after is not None:
                statement = statement.where(tuple_(*order) > after)
            for row in active.execute(statement).mappings():
                rows[row["scope_id"], row["binding_name"]] = row
                after = row["binding_name"], row[position]
        return rows.pop((scope_id, binding_name), None)

    token = _validation_read.set(take)
    try:
        yield
    finally:
        _validation_read.reset(token)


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
        if not for_update and (read := _validation_read.get()) is not None:
            prefetched = await connection.run_sync(read, scope_id, binding_name)
            if prefetched is not None:
                return StoredArtifactProcessingIntent.model_validate(dict(prefetched))
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        condition = (table.c.scope_id == scope_id) & (table.c.binding_name == binding_name)
        if for_update and connection.dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Even an unmatched UPDATE opens the
            # real write transaction before the read, protecting first inserts.
            await connection.execute(update(table).where(condition).values(dirty_generation=table.c.dirty_generation))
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
        await _lock_registration_sequence(connection)
        current = await self.load(connection, scope_id, binding_name, for_update=True)
        if current is not None:
            return current
        await _insert_registrations(connection, [(scope_id, binding_name)])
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
        selection = {"requested_scope_id": scope_id, "binding_names": names}
        existing = set((await connection.execute(_DIRTY_BINDING_SELECTION, selection)).scalars())
        if len(existing) != len(names):
            await _lock_registration_sequence(connection)
            existing = set((await connection.execute(_DIRTY_BINDING_SELECTION.with_for_update(), selection)).scalars())
            await _insert_registrations(connection, [(scope_id, name) for name in names if name not in existing])
        await connection.execute(
            _DIRTY_BINDING_ADVANCE,
            {**selection, "dirty_increment": increment},
        )

    async def reconcile_dirty(
        self, connection: AsyncConnection, binding_name: str, scope_ids: Sequence[str], /
    ) -> None:
        """Restore missing dirty signals for lagging cursors under the caller's locked fence."""
        scopes = tuple(dict.fromkeys(scope_ids))
        for scope in scopes:
            _require_key(scope, binding_name)
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        for start in range(0, len(scopes), SELECTION_BATCH_SIZE):
            batch = scopes[start : start + SELECTION_BATCH_SIZE]
            selection = (table.c.binding_name == binding_name) & table.c.scope_id.in_(batch)
            statement = select(table.c.scope_id).where(selection)
            existing = set(await connection.scalars(statement))
            if len(existing) != len(batch):
                # Match first publication's lock order and register only keys
                # still absent after waiting for a concurrent writer.
                await _lock_registration_sequence(connection)
                existing = set(await connection.scalars(statement.with_for_update()))
                await _insert_registrations(
                    connection, [(scope, binding_name) for scope in batch if scope not in existing]
                )
            # Cleaning requires this same lease. A concurrent source append can
            # advance dirty, so test the counters again in the UPDATE itself.
            await connection.execute(
                update(table)
                .where(selection, table.c.dirty_generation == table.c.clean_generation)
                .values(dirty_generation=table.c.dirty_generation + 1, is_dirty=True)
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
    ) -> StoredArtifactProcessingIntent:
        _require_nonnegative("generation", generation)
        current = await self.load(connection, scope_id, binding_name, for_update=True)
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
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        await connection.execute(
            update(table)
            .where(table.c.scope_id == scope_id, table.c.binding_name == binding_name)
            .values(
                handled_generation=handled,
                clean_generation=clean,
                consecutive_dream_attempts=min(current.consecutive_dream_attempts + 1, 4) if dream else 0,
                # The row lock above keeps all four counters current for both markers.
                is_requested=current.requested_generation > handled,
                is_dirty=current.dirty_generation > clean,
            )
        )
        return cast(StoredArtifactProcessingIntent, await self.load(connection, scope_id, binding_name))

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
        """Idempotently accept one member of the current frozen scan.

        The caller checks ready/running/retry exclusion and validates its fence
        in this transaction before calling. Existing accepted work is reused.
        """

        _require_nonnegative("scan_generation", scan_generation)
        state_table = ARTIFACT_PROCESSING_BINDING_STATES_TABLE
        state = (
            (
                await connection.execute(
                    select(
                        state_table.c.scan_in_progress,
                        state_table.c.scan_generation,
                        state_table.c.scan_upper_pending_sequence,
                    )
                    .where(state_table.c.binding_name == binding_name)
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if state is None or not state["scan_in_progress"] or state["scan_generation"] != scan_generation:
            raise InvalidRepositoryArgumentError("scan_generation", "automatic scan is not current")
        current = await self.load(connection, scope_id, binding_name, for_update=True)
        if current is None:
            raise InvalidRepositoryArgumentError("scope_id", "automatic member is not registered")
        if current.pending_sequence > int(state["scan_upper_pending_sequence"] or 0):
            raise InvalidRepositoryArgumentError("scope_id", "automatic member is outside the frozen scan")
        if current.last_auto_scan_generation >= scan_generation:
            return current
        requested = current.requested_generation
        if current.dirty_generation > current.clean_generation and requested == current.handled_generation:
            requested += 1
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        await connection.execute(
            update(table)
            .where(table.c.scope_id == scope_id, table.c.binding_name == binding_name)
            .values(
                requested_generation=requested,
                last_auto_scan_generation=scan_generation,
                is_requested=requested > current.handled_generation,
            )
        )
        return cast(StoredArtifactProcessingIntent, await self.load(connection, scope_id, binding_name))


async def _lock_registration_sequence(connection: AsyncConnection) -> None:
    """Serialize first registrations. Recheck missing keys under lock before allocating."""
    sequence = ARTIFACT_PROCESSING_SEQUENCES_TABLE
    if connection.dialect.name == "sqlite":
        seed = sqlite_insert(sequence).values(singleton=1, sequence=0).on_conflict_do_nothing()
    elif connection.dialect.name == "mysql":
        seed = mysql_insert(sequence).values(singleton=1, sequence=0)
        seed = seed.on_duplicate_key_update(sequence=sequence.c.sequence)
    else:
        raise InvalidRepositoryArgumentError("dialect", "processing intents require SQLite or MySQL")
    await connection.execute(seed)
    await connection.execute(update(sequence).where(sequence.c.singleton == 1).values(sequence=sequence.c.sequence))


async def _insert_registrations(connection: AsyncConnection, keys: Sequence[tuple[str, str]]) -> None:
    """Allocate consecutive sequences for distinct missing keys in caller order under the sequence lock."""
    if not keys:
        return
    sequence = ARTIFACT_PROCESSING_SEQUENCES_TABLE
    await connection.execute(
        update(sequence).where(sequence.c.singleton == 1).values(sequence=sequence.c.sequence + len(keys))
    )
    end = int(cast(int, await connection.scalar(select(sequence.c.sequence).where(sequence.c.singleton == 1))))
    await connection.execute(
        insert(ARTIFACT_PROCESSING_INTENTS_TABLE),
        [
            {"binding_name": name, "scope_id": scope, "pending_sequence": end - len(keys) + offset}
            for offset, (scope, name) in enumerate(keys, start=1)
        ],
    )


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
    "PendingInvocationObservation",
    "StoredArtifactProcessingIntent",
    "StoredIntent",
]
