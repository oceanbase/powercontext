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

"""Durable copies of admitted messages interrupted by a dependency or a stopped Worker.

Only the producer reads pages. A claim does not consume the copy: a node can
disappear during a retry. A later page retires messages whose intent has
advanced. The ordinary queue and its capacity are independent of this index.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache

from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.inference.budget import TOPIC_MEMORY_STAGES
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.processing_intents import StoredProcessingSchedule
from powercontext.builtin.persistence.supervision import database_utc_now
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_INTENTS_TABLE as intents
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_QUEUE_TABLE as queue
from powercontext.builtin.runtime.processing_queue import QueuedScope

_PAGE = 64
# Keep the Cartesian product of the two primary-key IN lists small. At
# 512 combinations SeekDB can scan whole gate ranges instead of point gets.
_MAX_LOOKUP_KEYS = 400
_PEER_INTERVAL = 5.0
_SEQUENCES_PER_MASK = 1024
_MAX_MASKS = 1024
_Gate = tuple[str | None, str | None]
_STAGES = {"generation": TOPIC_MEMORY_STAGES, "embedding": ("query_embedding", "document_embedding")}


def _gate(capability: str | None, stage: str | None) -> _Gate:
    if capability not in _STAGES:
        return None, None
    return capability, stage if stage in _STAGES[capability] else None


@lru_cache(maxsize=128)
def _names(binding: str) -> dict[_Gate, str]:
    # A registered binding is trimmed. Leading whitespace reserves a disjoint
    # namespace, and the digest keeps even a maximum-length plugin name in bounds.
    prefix = " deferred:v1:" + hashlib.sha256(binding.encode()).hexdigest()
    names: dict[_Gate, str] = {(None, None): prefix}
    for capability, stages in _STAGES.items():
        for stage in (None, *stages):
            names[capability, stage] = f"{prefix}:{capability}:{stage or '-'}"
    return names


def _revision(request: int, report: int) -> int:
    # Both counters only increase on the retained intent. For this one Scope
    # their sum changes iff either advanced. Use the whole signed BIGINT range
    # for the sum of two nonnegative BIGINTs. Only reserved copies use this
    # version; ordinary messages always carry the actual report generation.
    total = request + report
    return total if total < 1 << 63 else total - (1 << 64)


async def remember_stopped(connection: AsyncConnection, binding: str, item: QueuedScope) -> None:
    """Reoffer a cancelled shared-queue invocation under its original report.

    The claim release still holds the intent lock. Include any newer request
    accepted while the Worker ran, but preserve a matching dependency gate.
    """
    i, q = intents.c, queue.c
    rows = (
        await connection.execute(
            select(i.requested_generation, q.report_generation)
            .select_from(
                intents.outerjoin(queue, (q.scope_id == i.scope_id) & q.binding_name.in_(_names(binding).values()))
            )
            .where(
                i.binding_name == binding,
                i.scope_id == item.scope_id,
                i.is_requested.is_(True),
                i.report_generation == item.report_generation,
            )
        )
    ).all()
    if not rows:
        return
    request = rows[0].requested_generation
    revision = _revision(request, item.report_generation)
    if not any(row.report_generation == revision for row in rows):
        await remember_deferred(connection, binding, item, None, None, requested_generation=request)


async def remember_deferred(
    connection: AsyncConnection,
    binding: str,
    item: QueuedScope,
    capability: str | None,
    stage: str | None,
    *,
    requested_generation: int,
) -> None:
    """Called under the intent lock in the original token's release transaction."""
    names = _names(binding)
    name = names[_gate(capability, stage)]
    # A multi-stage retry can move to a different dependency without changing
    # the report version. Never let the old, healthy stage resubmit that work.
    await connection.execute(
        delete(queue).where(
            queue.c.scope_id == item.scope_id,
            queue.c.binding_name.in_([key for key in names.values() if key != name]),
        )
    )
    values = {
        "binding_name": name,
        "scope_id": item.scope_id,
        "report_generation": _revision(requested_generation, item.report_generation),
    }
    if connection.dialect.name == "sqlite":
        # Match SQLAlchemy's six-place datetime encoding for keyset comparisons.
        stmt = sqlite_insert(queue).values(**values, put_at=func.strftime("%Y-%m-%d %H:%M:%f000", "now"))
        await connection.execute(
            stmt.on_conflict_do_update(
                index_elements=[queue.c.binding_name, queue.c.scope_id],
                set_={"put_at": stmt.excluded.put_at, "report_generation": stmt.excluded.report_generation},
            )
        )
    else:
        insert = mysql_insert(queue).values(**values, put_at=func.utc_timestamp(6))
        await connection.execute(
            insert.on_duplicate_key_update(
                put_at=insert.inserted.put_at,
                report_generation=insert.inserted.report_generation,
            )
        )


@dataclass(slots=True)
class _Page:
    ready: deque[QueuedScope] = field(default_factory=deque)
    after: tuple[datetime, str] | None = None
    next_read: float = 0


class DeferredQueue:
    """Read a bounded page per active gate, round-robin across open gates."""

    def __init__(self, binding: str) -> None:
        self.binding = binding
        self.names = _names(binding)
        self.pages: OrderedDict[_Gate, _Page] = OrderedDict()
        self.discover_at = 0.0
        # A small pending set can wrap during an outage. For interruptions
        # beyond the local message cache, remember exact pending sequences in
        # sparse bitmaps. Eviction can only cause an extra admission check.
        self._masks: OrderedDict[tuple[int, int, int], dict[_Gate, int]] = OrderedDict()

    def remember_gate(
        self, sequence: int, generation: int, report: int, capability: str | None, stage: str | None
    ) -> None:
        page, offset = divmod(sequence, _SEQUENCES_PER_MASK)
        key = page, generation, report
        masks = self._masks.setdefault(key, {})
        bit = 1 << offset
        for gate in tuple(masks):
            masks[gate] &= ~bit
            if not masks[gate]:
                del masks[gate]
        gate = _gate(capability, stage)
        masks[gate] = masks.get(gate, 0) | bit
        self._masks.move_to_end(key)
        if len(self._masks) > _MAX_MASKS:
            self._masks.popitem(last=False)

    def _cached_gate(self, sequence: int, generation: int, report: int) -> _Gate | None:
        if not self._masks:
            return None
        page, offset = divmod(sequence, _SEQUENCES_PER_MASK)
        masks = self._masks.get((page, generation, report))
        if masks:
            bit = 1 << offset
            for gate, mask in masks.items():
                if mask & bit:
                    return gate
        return None

    async def held_requests(
        self, connection: AsyncConnection, rows: Sequence[StoredProcessingSchedule], paused: dict[str, bool]
    ) -> set[str]:
        """Check a discovery page before publishing. Reuse positive matches on subsequent wraps."""
        if not paused:
            return set()
        held: set[str] = set()
        unknown = {}
        for row in rows:
            gate = self._cached_gate(row.pending_sequence, row.requested_generation, row.report_generation)
            if gate is not None and self.names[gate] in paused:
                held.add(row.scope_id)
            else:
                unknown[row.scope_id] = row
        if unknown:
            gates = {name: gate for gate, name in self.names.items()}
            async for scope, name, version in self._matches(connection, paused, list(unknown), check_intent=False):
                row = unknown[scope]
                if version == _revision(row.requested_generation, row.report_generation):
                    held.add(scope)
                    self.remember_gate(
                        row.pending_sequence, row.requested_generation, row.report_generation, *gates[name]
                    )
        return held

    async def held_messages(
        self, paused: dict[str, bool], connection: AsyncConnection, scopes: Sequence[str]
    ) -> dict[str, bool]:
        """A shared queue can still hold messages published before the interruption."""
        return {
            scope: paused[name] async for scope, name, _ in self._matches(connection, paused, scopes, check_intent=True)
        }

    async def _matches(
        self,
        connection: AsyncConnection,
        paused: dict[str, bool],
        scopes: Sequence[str],
        *,
        check_intent: bool,
    ) -> AsyncIterator[tuple[str, str, int]]:
        q, i = queue.c, intents.c
        statement = select(q.scope_id, q.binding_name, q.report_generation).where(q.binding_name.in_(paused))
        if check_intent:
            # The producer already has both counters from its schedule read.
            # A consumer only has the ordinary queue message.
            statement = statement.add_columns(i.requested_generation, i.report_generation).select_from(
                queue.join(intents, (i.binding_name == self.binding) & (i.scope_id == q.scope_id))
            )
        size = _MAX_LOOKUP_KEYS // len(paused)
        for start in range(0, len(scopes), size):
            matches = await connection.execute(statement.where(q.scope_id.in_(scopes[start : start + size])))
            for row in matches:
                if not check_intent or row[2] == _revision(row[3], row[4]):
                    yield row[0], row[1], row[2]

    def due(self, now: float) -> bool:
        return bool(self.pages) or now >= self.discover_at

    def published(self, capability: str | None, stage: str | None, retry_at: float) -> None:
        # Further interruptions must not keep extending the first waiter's delay.
        self.pages.setdefault(_gate(capability, stage), _Page(next_read=retry_at))

    async def next_message(
        self,
        database: AsyncDatabase,
        now: float,
        *,
        shared: bool,
        blocked: Callable[[str, str | None], bool],
    ) -> QueuedScope | None:
        if now >= self.discover_at:
            # One bounded index probe at startup. Only shared queues can have
            # additional writers whose notifications this process did not see.
            unseen = [name for gate, name in self.names.items() if gate not in self.pages]
            name = None
            if unseen:
                async with database.transaction() as connection:
                    name = await connection.scalar(
                        select(queue.c.binding_name).where(queue.c.binding_name.in_(unseen)).limit(1)
                    )
            if name is None:
                self.discover_at = now + _PEER_INTERVAL if shared else float("inf")
            else:
                gate = next(gate for gate, key in self.names.items() if key == name)
                self.pages[gate] = _Page()

        for gate, page in tuple(self.pages.items()):
            capability, stage = gate
            if (not page.ready and now < page.next_read) or (capability and blocked(capability, stage)):
                continue
            self.pages.move_to_end(gate)
            if not page.ready:
                await self._read(database, gate, page, now)
            return page.ready.popleft() if page.ready else None
        return None

    async def _read(self, database: AsyncDatabase, gate: _Gate, page: _Page, now: float) -> None:
        name = self.names[gate]
        q, i = queue.c, intents.c
        statement = (
            select(
                q.scope_id,
                q.put_at,
                q.report_generation,
                i.requested_generation,
                i.report_generation.label("current_report"),
                i.is_requested,
                i.claim_token,
                i.claim_expires_at,
            )
            .select_from(queue.outerjoin(intents, (i.binding_name == self.binding) & (i.scope_id == q.scope_id)))
            .where(q.binding_name == name)
            .order_by(q.put_at, q.scope_id)
            .limit(_PAGE)
        )
        if page.after:
            statement = statement.where(q.put_at >= page.after[0], tuple_(q.put_at, q.scope_id) > page.after)
        async with database.transaction() as connection:
            rows = (await connection.execute(statement)).all()
            clock = await database_utc_now(connection) if any(r.claim_token for r in rows) else None

        stale = []
        for row in rows:
            if not row.is_requested or _revision(row.requested_generation, row.current_report) != row.report_generation:
                stale.append((row.scope_id, row.report_generation, row.put_at))
            elif not (row.claim_token and row.claim_expires_at and clock and row.claim_expires_at > clock):
                page.ready.append(QueuedScope(row.scope_id, row.current_report))
        if stale:
            # A later interruption may already have replaced this version. Bound
            # the delete by explicit primary keys even on SQLite without tuple seeks.
            async with database.transaction() as connection:
                await connection.execute(
                    delete(queue).where(
                        q.binding_name == name,
                        q.scope_id.in_([key[0] for key in stale]),
                        tuple_(q.scope_id, q.report_generation, q.put_at).in_(stale),
                    )
                )
        if len(rows) == _PAGE:
            page.after = rows[-1].put_at, rows[-1].scope_id
        elif not page.after and len(stale) == len(rows):
            del self.pages[gate]
            if not self.pages:
                self._masks.clear()
        else:
            # An active claim or a temporarily ineligible Scope must not pin the
            # head. Revisit after wrapping, including copies of completed retries.
            page.after = None
            page.next_read = now + 1
