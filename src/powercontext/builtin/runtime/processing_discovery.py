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

"""Bounded reconciliation of Source-driven Family progress at startup."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.supervision import ArtifactProcessingFence, ArtifactProcessingLeaseRepository
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_INTENTS_TABLE,
    PROFILE_POLICIES_TABLE,
    SOURCE_JOURNAL_HEADS_TABLE,
)


async def enabled_profile_scopes(connection: AsyncConnection, scope_ids: tuple[str, ...]) -> frozenset[str]:
    """Qualify one bounded automatic page before accepting any invocation.

    Hold enabled Policy rows through admission so concurrent policy changes
    serialize with the decision. This reads metadata only, before any Worker
    authorization, model construction, or retry state exists for the page.
    """

    if not scope_ids:
        return frozenset()
    table = PROFILE_POLICIES_TABLE
    rows = await connection.scalars(
        select(table.c.scope_id)
        .where(table.c.scope_id.in_(scope_ids), table.c.generation_enabled.is_(True))
        .with_for_update()
    )
    return frozenset(rows)


class SourceProcessingPendingProvider:
    """Inspect journal metadata, never Source bodies, prompts, or models."""

    def __init__(self, database: AsyncDatabase, binding_name: str, artifact_family: str) -> None:
        self._database = database
        self._binding = binding_name
        self._family = artifact_family

    async def reconcile(self, after_scope_id: str | None, limit: int, *, fence: ArtifactProcessingFence) -> str | None:
        heads = SOURCE_JOURNAL_HEADS_TABLE
        intent_table = ARTIFACT_PROCESSING_INTENTS_TABLE
        # Keep paging by journal head, including already dirty Scopes. Filtering
        # those out in SQL could turn one reconciliation page into a full scan.
        statement = (
            select(heads.c.scope_id, heads.c.position, intent_table.c.dirty_generation, intent_table.c.clean_generation)
            .outerjoin(
                intent_table,
                (intent_table.c.scope_id == heads.c.scope_id) & (intent_table.c.binding_name == self._binding),
            )
            .order_by(heads.c.scope_id)
            .limit(limit)
        )
        if after_scope_id is not None:
            statement = statement.where(heads.c.scope_id > after_scope_id)
        if self._family == "profile":
            statement = statement.join(PROFILE_POLICIES_TABLE, PROFILE_POLICIES_TABLE.c.scope_id == heads.c.scope_id)
            statement = statement.where(PROFILE_POLICIES_TABLE.c.generation_enabled.is_(True))
        leases = ArtifactProcessingLeaseRepository()
        async with self._database.transaction() as connection:
            rows = (await connection.execute(statement)).all()
            # Only pages with a missing or clean intent can need repair. Take
            # the publication fence before checking cursors on those pages.
            candidates = [(scope, high) for scope, high, dirty, clean in rows if dirty == clean]
            if candidates:
                await leases.require_fence(connection, fence)
            else:
                await leases.check_read_fence(connection, fence)
            intents = ArtifactProcessingIntentRepository()
            cursors = await SourceCursorRepository().load_many(
                connection, [row.scope_id for row in rows], self._binding
            )
            for scope, high in candidates:
                cursor = cursors.get(scope)
                if int(high) <= (0 if cursor is None else cursor.cursor.sequence):
                    continue
                # A concurrent append may have marked this binding since the page read.
                intent = await intents.load(connection, scope, self._binding, for_update=True)
                if intent is None or intent.dirty_generation == intent.clean_generation:
                    await intents.mark_dirty(connection, scope, self._binding)
        return str(rows[-1][0]) if len(rows) == limit else None
