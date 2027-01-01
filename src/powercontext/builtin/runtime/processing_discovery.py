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
    SCOPES_TABLE,
    SOURCE_JOURNAL_HEADS_TABLE,
)


async def enabled_processing_scopes(
    connection: AsyncConnection,
    scope_ids: tuple[str, ...],
    *,
    requested_binding: str | None = None,
) -> frozenset[str]:
    """Filter a bounded page. Only previously requested work can include explicit Dreams."""
    if not scope_ids:
        return frozenset()
    table = SCOPES_TABLE
    statement = (
        select(table.c.scope_id, table.c.processing_enabled)
        .where(table.c.scope_id.in_(scope_ids))
        .order_by(table.c.scope_id)
    )
    # Admission precedes the Intent lock. Avoid taking the Scope lock in reverse order.
    # Dispatch, claim and the final commit all check the processing switch again.
    rows = await connection.execute(statement)
    paused = tuple(scope_id for scope_id, enabled in rows if not enabled)
    enabled = frozenset(scope_ids).difference(paused)
    if not paused or requested_binding is None:
        return enabled

    # An explicit Dream over existing Artifacts shares the worker, but consumes no Source window.
    from powercontext.builtin.dream.bindings import operations_for_binding
    from powercontext.builtin.persistence.dream import DreamRepository

    pending = await DreamRepository().next_pending_by_scope(
        connection, paused, operations_for_binding(requested_binding), binding=requested_binding
    )
    return enabled.union(
        scope for scope, record in pending.items() if record.request is not None and not record.request.sources
    )


async def runnable_source_scopes(
    connection: AsyncConnection,
    scope_ids: tuple[str, ...],
    *,
    binding: str,
    enabled: bool,
    automatic: bool = True,
) -> frozenset[str]:
    """Skip automatic worker starts while all origins are backing off and there is no room for new input."""
    from powercontext.builtin.artifacts.profile.models import PROFILE_SOURCE_WINDOW_BINDING
    from powercontext.builtin.dream.bindings import operations_for_binding
    from powercontext.builtin.persistence.dream import DreamRepository
    from powercontext.builtin.persistence.errors import InvalidStoredPayloadError
    from powercontext.builtin.runtime.processing_schedule import cursor_time

    if automatic and binding == PROFILE_SOURCE_WINDOW_BINDING:
        allowed = await enabled_profile_scopes(connection, scope_ids, binding)
        scope_ids = tuple(scope for scope in scope_ids if scope in allowed)
    if not scope_ids:
        return frozenset()
    try:
        cursors = await SourceCursorRepository().load_many(connection, scope_ids, binding)
    except InvalidStoredPayloadError:
        # The owning worker reports a corrupt cursor. It must not strand a whole admission page.
        return frozenset(scope_ids)
    split = {scope: row.cursor for scope, row in cursors.items() if row.cursor.progress}
    if not split:
        return frozenset(scope_ids)
    now = await cursor_time(connection)
    heads = SOURCE_JOURNAL_HEADS_TABLE.c
    rows = await connection.execute(select(heads.scope_id, heads.position).where(heads.scope_id.in_(split.keys())))
    waiting = tuple(
        scope for scope, head in rows if not split[scope].runnable(head if enabled else split[scope].through, now)
    )
    if not waiting:
        return frozenset(scope_ids)
    # Dream work shares this binding but does not depend on the Source cursor.
    dreams = await DreamRepository().next_pending_by_scope(
        connection, waiting, operations_for_binding(binding), binding=binding
    )
    return frozenset(scope_ids).difference(waiting).union(dreams)


async def enabled_profile_scopes(
    connection: AsyncConnection, scope_ids: tuple[str, ...], binding: str
) -> frozenset[str]:
    """Qualify one bounded automatic page before accepting any invocation.

    Hold enabled Policy rows through admission so concurrent policy changes
    serialize with the decision. This reads metadata only, before any Worker
    authorization, model construction, or retry state exists for the page.
    """

    if not scope_ids:
        return frozenset()
    # Policy changes and publication lock the intent before the policy. Take the same
    # locks here before admit_many revisits these intents. SQLite already holds the writer.
    if connection.dialect.name != "sqlite":
        intents = ARTIFACT_PROCESSING_INTENTS_TABLE.c
        await connection.execute(
            select(intents.scope_id)
            .where(intents.binding_name == binding, intents.scope_id.in_(scope_ids))
            .order_by(intents.scope_id)
            .with_for_update()
        )
    table = PROFILE_POLICIES_TABLE
    rows = await connection.scalars(
        select(table.c.scope_id)
        .where(table.c.scope_id.in_(scope_ids), table.c.generation_enabled.is_(True))
        .with_for_update()
    )
    return frozenset(rows)


class SourceProcessingPendingProvider:
    """Inspect journal metadata, never Source bodies, prompts, or models."""

    def __init__(
        self, database: AsyncDatabase, binding_name: str, artifact_family: str, *, independent_cursors: bool = True
    ) -> None:
        self._database = database
        self._binding = binding_name
        self._family = artifact_family
        self._independent_cursors = independent_cursors

    async def ready_requests(self, connection: AsyncConnection, scopes: frozenset[str]) -> frozenset[str]:
        # An accepted continuation survives a restart. Keep it out of the queue
        # during backoff, without taking policy locks outside automatic admission.
        if not scopes or self._family not in {"memory", "profile", "experience"}:
            return scopes
        return await runnable_source_scopes(
            connection, tuple(scopes), binding=self._binding, enabled=self._independent_cursors, automatic=False
        )

    async def reconcile(self, after_scope_id: str | None, limit: int, *, fence: ArtifactProcessingFence) -> str | None:
        heads = SOURCE_JOURNAL_HEADS_TABLE
        statement = select(heads.c.scope_id, heads.c.position).order_by(heads.c.scope_id).limit(limit)
        # Portable restores omit intents. Rebuild pending work even for paused Scopes
        # so the first scheduled scan after re-enabling can see the backlog.
        if after_scope_id is not None:
            statement = statement.where(heads.c.scope_id > after_scope_id)
        if self._family == "profile":
            statement = statement.join(PROFILE_POLICIES_TABLE, PROFILE_POLICIES_TABLE.c.scope_id == heads.c.scope_id)
            statement = statement.where(PROFILE_POLICIES_TABLE.c.generation_enabled.is_(True))
        async with self._database.transaction() as connection:
            await ArtifactProcessingLeaseRepository().require_fence(connection, fence)
            rows = (await connection.execute(statement)).all()
            intents = ArtifactProcessingIntentRepository()
            cursors = SourceCursorRepository()
            for scope, high in rows:
                cursor = await cursors.load(connection, scope, self._binding)
                if int(high) <= (0 if cursor is None else cursor.cursor.sequence):
                    continue
                intent = await intents.load(connection, scope, self._binding, for_update=True)
                if intent is None or intent.dirty_generation == intent.clean_generation:
                    await intents.mark_dirty(connection, scope, self._binding)
        return str(rows[-1][0]) if len(rows) == limit else None
