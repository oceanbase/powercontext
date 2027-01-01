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

"""Source reads whose purpose is Artifact generation."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.inference.input_guard import recheck_model_retries
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.sources import SourceRepository, StoredSource
from powercontext.builtin.persistence.tables import SCOPES_TABLE
from powercontext.builtin.runtime.errors import InvalidRuntimeRequestError
from powercontext.builtin.source_eligibility import is_generation_eligible, require_source_eligible
from powercontext.sources import SourceRef


async def require_processing_enabled(
    connection: AsyncConnection, scope_id: str, /, *, expected_version: int | None = None, for_update: bool = False
) -> int:
    """Check admission, or serialize publication with Scope changes.

    SDK-only journals may have no managed Scope. Their implicit version is zero.
    """
    table = SCOPES_TABLE
    statement = select(table.c.processing_enabled, table.c.version).where(table.c.scope_id == scope_id)
    if for_update:
        if connection.dialect.name == "sqlite":
            # SELECT FOR UPDATE is ignored by SQLite. Reserve the writer before reading.
            await connection.execute(update(table).where(table.c.scope_id == scope_id).values(version=table.c.version))
        statement = statement.with_for_update()
    row = (await connection.execute(statement)).first()
    if row is not None and not row.processing_enabled:
        raise InvalidRuntimeRequestError("scope_processing_disabled")
    version = 0 if row is None else int(row.version)
    if expected_version is not None and expected_version != version:
        raise InvalidRuntimeRequestError("scope_processing_changed")
    return version


async def check_processing_inputs(
    connection: AsyncConnection,
    scope_id: str,
    repository: SourceRepository,
    refs: Sequence[SourceRef],
    /,
    *,
    expected_version: int | None = None,
    for_update: bool = False,
) -> None:
    """Validate the complete model input, independently of the final citations."""
    # Check pauses before preparing a request. At publication, lock originals
    # before the consuming Scope, in the same order as Atomic Memory and Dream.
    if not for_update:
        await require_processing_enabled(connection, scope_id, expected_version=expected_version)
    if refs and not await repository.check_inputs(connection, scope_id, refs, for_update=for_update):
        raise InvalidRuntimeRequestError("source_input_unavailable")
    if for_update:
        await require_processing_enabled(connection, scope_id, expected_version=expected_version, for_update=True)


@asynccontextmanager
async def guard_generation(
    database: AsyncDatabase,
    scope_id: str,
    repository: SourceRepository,
    refs: tuple[SourceRef, ...],
    version: int | None,
) -> AsyncIterator[None]:
    """Check selected model inputs just before dispatch, including any provider retry."""
    if version is None and not refs:
        yield
        return

    async def check() -> None:
        async with database.transaction() as connection:
            if version is not None:
                await check_processing_inputs(connection, scope_id, repository, refs, expected_version=version)
            elif not await repository.check_inputs(connection, scope_id, refs):
                # An Artifact-only Dream can project root Sources while processing is paused.
                raise InvalidRuntimeRequestError("source_input_unavailable")

    await check()
    with recheck_model_retries(check):
        yield


class GenerationSourceAccess:
    """Keep generation reads and Source eligibility inseparable."""

    def __init__(self, repository: SourceRepository, /) -> None:
        self._repository = repository

    @property
    def repository(self) -> SourceRepository:
        return self._repository

    async def require_for_generation(
        self,
        connection: AsyncConnection,
        scope_id: str,
        refs: Sequence[SourceRef],
        /,
        *,
        allow_working_notes: bool = False,
    ) -> tuple[StoredSource, ...]:
        """Resolve explicit references, rejecting the whole request if any is ineligible."""

        rows = await self._repository.get_many(connection, scope_id, refs)
        for row in rows:
            require_source_eligible(row.ref, row.value, allow_working_notes=allow_working_notes)
        return rows

    async def list_window_for_generation(
        self,
        connection: AsyncConnection,
        scope_id: str,
        /,
        *,
        after: int,
        through: int,
    ) -> tuple[StoredSource, ...]:
        """Resolve one bounded journal window and omit valid lineage-only Sources."""

        rows = await self._repository.list_window(connection, scope_id, after=after, through=through)
        return tuple(row for row in rows if is_generation_eligible(row.value))


__all__ = ["GenerationSourceAccess", "check_processing_inputs", "guard_generation", "require_processing_enabled"]
