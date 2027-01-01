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

"""Source-window cursor persistence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.codec import dump_model, load_model, stored_bytes
from powercontext.builtin.persistence.database import SELECTION_BATCH_SIZE
from powercontext.builtin.persistence.errors import (
    GenerationConflictError,
    InvalidRepositoryArgumentError,
    InvalidStoredPayloadError,
)
from powercontext.builtin.persistence.tables import SOURCE_CURSORS_TABLE, SOURCES_TABLE
from powercontext.builtin.sources import SourceCursor
from powercontext.builtin.sources.journal import MAX_PENDING_POSITIONS
from powercontext.builtin.sources.origin_cursor import OriginWindow, recover_page, register_page
from powercontext.builtin.triggers.source_window import SOURCE_WINDOW_TRIGGER_NAME
from powercontext.limits import MAX_BINDING_NAME_LENGTH, MAX_SCOPE_ID_LENGTH

if TYPE_CHECKING:
    from powercontext.builtin.persistence.sources import SourceRepository


MAX_CURSOR_BYTES = 32 * 1024


class StoredSourceCursor(BaseModel):
    """A decoded Source cursor at one compare-and-swap generation."""

    scope_id: str
    binding_name: str
    cursor: SourceCursor
    generation: int


class SourceCursorRepository:
    """Persist source-window cursors with generation CAS."""

    async def select_window(
        self,
        connection: AsyncConnection,
        scope_id: str,
        cursor: SourceCursor,
        *,
        sources: SourceRepository,
        binding_name: str,
        head: int,
        limit: int,
        enabled: bool,
        mode: Literal["manual", "worker", "scheduled"] = "scheduled",
    ) -> OriginWindow | None:
        """Select a single origin or leave the family's contiguous path in control.

        A previously split page must drain before disabling, even if no more
        references are being delivered. Never scan a new page in that case.
        """
        from powercontext.builtin.runtime.processing_schedule import cursor_time

        if cursor.progress is None and (
            cursor.sequence == head or not enabled or not await sources.has_deliveries(connection, scope_id)
        ):
            return None
        head = head if enabled else min(head, cursor.through)
        now = await cursor_time(connection) if cursor.progress is not None else 0
        # A manual retry never jumps ahead of ready work or another readable page.
        # The normal selector still enforces the frozen prefix and its batch limit.
        if mode == "manual" and cursor.progress is not None and not cursor.runnable(head, now):
            retry = cursor.progress.next_retry
            if retry is not None:
                now = retry.retry_at
        return await self.select_origin_window(
            connection,
            scope_id,
            cursor,
            binding_name=binding_name,
            head=head,
            limit=limit,
            now=now,
            background=mode == "worker",
        )

    async def select_origin_window(
        self,
        connection: AsyncConnection,
        scope_id: str,
        cursor: SourceCursor,
        *,
        head: int,
        limit: int,
        now: int,
        background: bool = False,
        binding_name: str = SOURCE_WINDOW_TRIGGER_NAME,
    ) -> OriginWindow:
        """Select one origin. Scan at most one bounded metadata page per invocation."""

        if cursor.through > head:
            raise InvalidStoredPayloadError("source-cursor", binding_name, "cursor beyond journal head")
        if limit <= 0:
            raise InvalidRepositoryArgumentError("limit", "must be positive")
        if not cursor.runnable(head, now):
            return OriginWindow(cursor)
        progress = cursor.progress
        key = progress.ready(now) if progress else None
        # When automatic runs are farther apart than the retry delay, a
        # permanently failing origin is ready at every run. Register one
        # more page alongside its retry, then drain that page on later runs.
        if key is None or (
            progress is not None and progress.pending[key].attempts and cursor.through < head and progress.can_scan()
        ):
            count = min(head - cursor.through, limit, progress.free_positions if progress else MAX_PENDING_POSITIONS)
            page = await _origin_page(connection, scope_id, binding_name, cursor.through + 1, count)
            cursor = register_page(cursor, page)
        elif progress is not None and not progress.pending[key].positions:
            start = progress.pending[key].resume_from
            page = await _origin_page(
                connection, scope_id, binding_name, start, min(MAX_PENDING_POSITIONS, cursor.through - start + 1)
            )
            cursor = recover_page(progress, key, page, limit)

        progress = cursor.progress
        if background and progress is not None and not progress.background:
            progress = progress.model_copy(update={"background": True})
            cursor = SourceCursor.model_validate({"sequence": progress})
        if progress is not None and key is None:
            key = progress.ready(now)
        if progress is None or key is None or not progress.pending[key].positions:
            return OriginWindow(cursor)
        row = progress.pending[key]
        size = min(limit, row.batch_limit or limit)
        return OriginWindow(cursor, key, row.positions[:size], row.attempts)

    async def load(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding_name: str,
        /,
        *,
        for_update: bool = False,
    ) -> StoredSourceCursor | None:
        _require_identifier("scope_id", scope_id, MAX_SCOPE_ID_LENGTH)
        _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)
        statement = select(SOURCE_CURSORS_TABLE).where(
            SOURCE_CURSORS_TABLE.c.scope_id == scope_id,
            SOURCE_CURSORS_TABLE.c.binding_name == binding_name,
        )
        if for_update:
            statement = statement.with_for_update()
        row = (await connection.execute(statement)).mappings().one_or_none()
        return None if row is None else _decode_row(row)

    async def load_many(
        self,
        connection: AsyncConnection,
        scope_ids: Sequence[str],
        binding_name: str,
        /,
    ) -> dict[str, StoredSourceCursor]:
        """Return the cursors that exist for one binding across a Scope selection."""

        _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)
        scopes: dict[str, None] = {}
        for scope_id in scope_ids:
            _require_identifier("scope_id", scope_id, MAX_SCOPE_ID_LENGTH)
            scopes.setdefault(scope_id, None)
        ordered = tuple(scopes)
        loaded: dict[str, StoredSourceCursor] = {}
        for start in range(0, len(ordered), SELECTION_BATCH_SIZE):
            batch = ordered[start : start + SELECTION_BATCH_SIZE]
            rows = (
                await connection.execute(
                    select(SOURCE_CURSORS_TABLE).where(
                        SOURCE_CURSORS_TABLE.c.scope_id.in_(batch),
                        SOURCE_CURSORS_TABLE.c.binding_name == binding_name,
                    )
                )
            ).mappings()
            for row in rows:
                loaded[str(row["scope_id"])] = _decode_row(row)
        return loaded

    async def save(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding_name: str,
        cursor: SourceCursor,
        /,
        *,
        expected_generation: int | None,
    ) -> StoredSourceCursor:
        _require_identifier("scope_id", scope_id, MAX_SCOPE_ID_LENGTH)
        _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)
        if expected_generation is not None and expected_generation < 1:
            raise InvalidRepositoryArgumentError("expected_generation", "must be positive")
        payload = dump_model(cursor, kind="source-cursor", name=binding_name)
        if len(payload) > MAX_CURSOR_BYTES or not _supported(cursor, binding_name):
            raise InvalidRepositoryArgumentError("cursor", "unsupported cursor for binding")
        if expected_generation is None:
            generation = 1
            created = await _insert_if_absent(
                connection,
                scope_id=scope_id,
                binding_name=binding_name,
                cursor=payload,
                generation=generation,
            )
            if not created:
                # The unique constraint is the initial-generation CAS. Read only
                # on conflict to report the generation that won the race.
                existing = await self.load(
                    connection,
                    scope_id,
                    binding_name,
                    for_update=True,
                )
                if existing is None:
                    raise GenerationConflictError(binding_name, None, None)
                raise GenerationConflictError(binding_name, None, existing.generation) from None
        else:
            generation = expected_generation + 1
            result = await connection.execute(
                update(SOURCE_CURSORS_TABLE)
                .where(
                    SOURCE_CURSORS_TABLE.c.scope_id == scope_id,
                    SOURCE_CURSORS_TABLE.c.binding_name == binding_name,
                    SOURCE_CURSORS_TABLE.c.generation == expected_generation,
                )
                .values(cursor=payload, generation=generation)
            )
            if result.rowcount != 1:
                actual = await self.load(connection, scope_id, binding_name)
                raise GenerationConflictError(
                    binding_name,
                    expected_generation,
                    None if actual is None else actual.generation,
                )
        return StoredSourceCursor(
            scope_id=scope_id,
            binding_name=binding_name,
            cursor=cursor,
            generation=generation,
        )


async def _insert_if_absent(
    connection: AsyncConnection,
    *,
    scope_id: str,
    binding_name: str,
    cursor: bytes,
    generation: int,
) -> bool:
    values = {
        "scope_id": scope_id,
        "binding_name": binding_name,
        "cursor": cursor,
        "generation": generation,
    }
    if connection.dialect.name == "sqlite":
        statement = sqlite_insert(SOURCE_CURSORS_TABLE).values(**values).on_conflict_do_nothing()
    elif connection.dialect.name == "mysql":
        # OceanBase MySQL mode accepts SAVEPOINT but does not retain it for
        # RELEASE/ROLLBACK. INSERT IGNORE keeps first creation atomic without
        # relying on a nested transaction; all values are validated first, so
        # the only ignored error is the table's cursor identity conflict.
        statement = mysql_insert(SOURCE_CURSORS_TABLE).values(**values).prefix_with("IGNORE")
    else:
        raise InvalidRepositoryArgumentError("dialect", f"{connection.dialect.name!r} does not support source cursors")
    result = await connection.execute(statement)
    return result.rowcount == 1


async def _origin_page(
    connection: AsyncConnection, scope_id: str, binding_name: str, start: int, count: int
) -> tuple[str, ...]:
    source = SOURCES_TABLE.c
    rows = (
        await connection.execute(
            select(source.journal_position, source.origin_scope_id)
            .where(source.scope_id == scope_id, source.journal_position.between(start, start + count - 1))
            .order_by(source.journal_position)
        )
    ).all()
    if len(rows) != count or any(row.journal_position != start + i for i, row in enumerate(rows)):
        raise InvalidStoredPayloadError("source-cursor", binding_name, "journal position missing")
    return tuple(row.origin_scope_id if row.origin_scope_id is not None else scope_id for row in rows)


def _supported(cursor: SourceCursor, binding_name: str) -> bool:
    from powercontext.builtin.persistence.sources import SOURCE_PROCESSING_BINDINGS

    return cursor.progress is None or binding_name in SOURCE_PROCESSING_BINDINGS


def decode_source_cursor(payload: bytes, binding_name: str) -> SourceCursor:
    if len(payload) > MAX_CURSOR_BYTES:
        raise InvalidStoredPayloadError("source-cursor", binding_name, "oversize cursor")
    cursor = load_model(SourceCursor, payload, kind="source-cursor", name=binding_name)
    if not cursor.model_fields_set or not _supported(cursor, binding_name):
        raise InvalidStoredPayloadError("source-cursor", binding_name, "unsupported cursor for binding")
    return cursor


def _decode_row(row: Mapping[Any, Any]) -> StoredSourceCursor:
    return StoredSourceCursor(
        scope_id=str(row["scope_id"]),
        binding_name=str(row["binding_name"]),
        cursor=decode_source_cursor(stored_bytes(row["cursor"], column="cursor"), str(row["binding_name"])),
        generation=int(row["generation"]),
    )


def _require_identifier(field: str, value: object, maximum: int) -> None:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise InvalidRepositoryArgumentError(field, "must be a non-empty trimmed string")
    if len(value) > maximum:
        raise InvalidRepositoryArgumentError(field, f"must not exceed {maximum} characters")
