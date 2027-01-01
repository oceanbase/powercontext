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

"""Durable block observation and conditional, idempotent Topic recovery."""

from datetime import UTC
from uuid import uuid4

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.topic_memory.processing import (
    TopicMemoryBlockConflictError,
    TopicMemoryBlockNotFoundError,
    TopicMemoryProcessingStatus,
    TopicMemoryWorkBlock,
)
from powercontext.builtin.persistence.cursors import SourceCursorRepository, StoredSourceCursor
from powercontext.builtin.persistence.processing import ArtifactProcessingPendingRepository, lock_source_head
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.supervision import database_utc_now
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_INTENTS_TABLE as INTENTS,
)
from powercontext.builtin.persistence.tables import (
    SOURCE_JOURNAL_HEADS_TABLE as HEADS,
)
from powercontext.builtin.persistence.tables import (
    TOPIC_MEMORY_PROCESSING_TARGETS_TABLE as TARGETS,
)
from powercontext.builtin.persistence.tables import (
    TOPIC_MEMORY_WORK_BLOCKS_TABLE as BLOCKS,
)
from powercontext.builtin.persistence.tables import (
    TOPIC_MEMORY_WORK_BUDGETS_TABLE as BUDGETS,
)
from powercontext.builtin.persistence.topic_memory_budget import (
    active_topic_memory_frontier,
    exhausted_reason,
    load_topic_memory_work_budget,
)


def has_fresh_topic_work(cursor: StoredSourceCursor | None) -> bool:
    """An exhausted origin cannot block other untried origins in this target."""
    if cursor is None or cursor.cursor.progress is None:
        return False
    return any(
        not row.attempts and row.first > cursor.cursor.sequence + 1 for row in cursor.cursor.progress.pending.values()
    )


async def topic_memory_status_snapshot(connection: AsyncConnection, scope_id: str, binding_name: str):
    """Project existing evidence from one snapshot without observing or repairing it.

    A spent allowance alone cannot attest that its final Worker stopped. Only a
    retained diagnostic matching the current frontier and attempt proves a block.
    """
    cursor = await SourceCursorRepository().load(connection, scope_id, binding_name)
    after = 0 if cursor is None else cursor.cursor.sequence
    head = await connection.scalar(select(HEADS.c.position).where(HEADS.c.scope_id == scope_id)) or 0
    target = await connection.scalar(
        select(TARGETS.c.source_through).where(TARGETS.c.scope_id == scope_id, TARGETS.c.binding_name == binding_name)
    )
    active = None
    if cursor is not None and cursor.cursor.progress:
        active = await active_topic_memory_frontier(connection, scope_id, binding_name)
    budget = await load_topic_memory_work_budget(
        connection, scope_id, binding_name, after if active is None else active
    )
    block = None
    through = head if target is None else target
    if (
        budget is not None
        and through > after
        and (reason := exhausted_reason(budget))
        and not has_fresh_topic_work(cursor)
    ):
        row = (
            (
                await connection.execute(
                    select(BLOCKS).where(
                        BLOCKS.c.scope_id == scope_id,
                        BLOCKS.c.binding_name == binding_name,
                        BLOCKS.c.source_after == after,
                        BLOCKS.c.attempt_id == budget["attempt_id"],
                        BLOCKS.c.error_code == reason,
                        BLOCKS.c.retried_at.is_(None),
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is not None:
            block = _block(row)
    status = TopicMemoryProcessingStatus(
        state="blocked" if block is not None else "idle" if after >= head and target is None else "pending",
        source_cursor=after,
        source_head=head,
        target_source_through=target,
        block=block,
    )
    return status, budget


async def read_topic_memory_processing_status(connection: AsyncConnection, scope_id: str, binding_name: str):
    status, budget = await topic_memory_status_snapshot(connection, scope_id, binding_name)
    return {
        **status.model_dump(mode="json"),
        "budget": None
        if budget is None
        else {
            name: budget[name]
            for name in ("source_after", "source_through", "attempt_source_through", "attempts", "requests", "tokens")
        },
    }


async def observe_topic_memory_block(
    connection: AsyncConnection, scope_id: str, binding_name: str, *, worker_stopped: bool = False
) -> TopicMemoryWorkBlock | None:
    """Record the first observation; an active final attempt may still publish.

    Only the dispatcher/failed Worker can attest that the Worker has stopped.
    Status readers instead require a finished attempt or one whose claim is gone.
    Legacy rows carry an observation timestamp, never an invented failure time.
    """
    cursor = await SourceCursorRepository().load(connection, scope_id, binding_name)
    after = 0 if cursor is None else cursor.cursor.sequence
    row = await load_topic_memory_work_budget(connection, scope_id, binding_name, after)
    if row is None or not exhausted_reason(row):
        return None
    if has_fresh_topic_work(cursor):
        return None
    observed_attempt = row
    # Serialize observation with capture, begin, publication and explicit retry.
    await lock_source_head(connection, scope_id)
    cursor = await SourceCursorRepository().load(connection, scope_id, binding_name, for_update=True)
    after = 0 if cursor is None else cursor.cursor.sequence
    row = await load_topic_memory_work_budget(connection, scope_id, binding_name, after, for_update=True)
    if row is None or not (reason := exhausted_reason(row)) or has_fresh_topic_work(cursor):
        return None
    target = await connection.scalar(
        select(TARGETS.c.source_through)
        .where(TARGETS.c.scope_id == scope_id, TARGETS.c.binding_name == binding_name)
        .with_for_update()
    )
    head = await connection.scalar(select(HEADS.c.position).where(HEADS.c.scope_id == scope_id).with_for_update())
    through = head if target is None else target
    if through is None or through <= after:
        return None
    existing = (
        (
            await connection.execute(
                select(BLOCKS)
                .where(
                    BLOCKS.c.scope_id == scope_id,
                    BLOCKS.c.binding_name == binding_name,
                    BLOCKS.c.source_after == after,
                    BLOCKS.c.attempt_id == row["attempt_id"],
                )
                .with_for_update()
            )
        )
        .mappings()
        .one_or_none()
    )
    if existing is not None:
        return _block(existing)
    if not worker_stopped and row["started_at"] is not None and row["finished_at"] is None:
        if observed_attempt["attempt_id"] != row["attempt_id"]:
            # A replacement attempt appeared while acquiring the locks. Its
            # owner was not inspected, so it must remain pending on this read.
            return None
        # The attempt is alive while the intent row carries its claim, expired or not: its holder can still
        # publish until a successor replaces the token. A token that is gone never returns, so a plain read
        # can only err towards leaving the attempt pending.
        claim = await connection.scalar(
            select(INTENTS.c.claim_token).where(INTENTS.c.scope_id == scope_id, INTENTS.c.binding_name == binding_name)
        )
        if claim is not None and claim == row["holder_id"]:
            return None
    now = await database_utc_now(connection)
    block_id = str(uuid4())
    await connection.execute(
        insert(BLOCKS).values(
            block_id=block_id,
            **{
                name: row[name]
                for name in (
                    "scope_id",
                    "binding_name",
                    "source_after",
                    "attempt_id",
                    "attempts",
                    "requests",
                    "tokens",
                    "last_error_code",
                )
            },
            source_through=row["attempt_source_through"],
            budget_source_through=row["source_through"],
            target_source_through=through,
            error_code=reason,
            blocked_at=now,
        )
    )
    return await get_topic_memory_block(connection, scope_id, binding_name, block_id)


async def get_topic_memory_block(
    connection: AsyncConnection, scope_id: str, binding_name: str, block_id: str, *, for_update: bool = False
) -> TopicMemoryWorkBlock:
    statement = select(BLOCKS).where(
        BLOCKS.c.block_id == block_id,
        BLOCKS.c.scope_id == scope_id,
        BLOCKS.c.binding_name == binding_name,
    )
    if for_update:
        statement = statement.with_for_update()
    row = (await connection.execute(statement)).mappings().one_or_none()
    if row is None:
        raise TopicMemoryBlockNotFoundError
    return _block(row)


async def retry_topic_memory_block(
    connection: AsyncConnection, scope_id: str, binding_name: str, block_id: str
) -> TopicMemoryWorkBlock:
    """Grant one new allowance for an observed block, retaining its audit record."""
    block = await get_topic_memory_block(connection, scope_id, binding_name, block_id)
    if block.retried_at is not None:
        return block
    await lock_source_head(connection, scope_id)
    # The first read may have pinned an older MySQL repeatable-read snapshot.
    block = await get_topic_memory_block(connection, scope_id, binding_name, block_id, for_update=True)
    if block.retried_at is not None:
        return block
    cursor = await SourceCursorRepository().load(connection, scope_id, binding_name, for_update=True)
    after = 0 if cursor is None else cursor.cursor.sequence
    row = await load_topic_memory_work_budget(connection, scope_id, binding_name, after, for_update=True)
    if (
        row is None
        or after != block.source_after
        or row["attempt_id"] != block.attempt_id
        or exhausted_reason(row) != block.error_code
    ):
        raise TopicMemoryBlockConflictError
    await connection.execute(
        delete(BUDGETS).where(
            BUDGETS.c.scope_id == scope_id,
            BUDGETS.c.binding_name == binding_name,
            BUDGETS.c.source_after == after,
            BUDGETS.c.attempt_id == block.attempt_id,
        )
    )
    pending = await ArtifactProcessingPendingRepository().request_flush(connection, scope_id, binding_name)
    if pending is None:
        raise TopicMemoryBlockConflictError
    intents = ArtifactProcessingIntentRepository()
    intent = await intents.request(connection, scope_id, binding_name)
    await intents.lift_block(connection, scope_id, binding_name)
    await connection.execute(
        update(BLOCKS)
        .where(BLOCKS.c.block_id == block_id)
        .values(
            retried_at=await database_utc_now(connection),
            retry_request_generation=intent.requested_generation,
        )
    )
    return await get_topic_memory_block(connection, scope_id, binding_name, block_id)


def _block(row) -> TopicMemoryWorkBlock:
    return TopicMemoryWorkBlock(
        block_id=row["block_id"],
        **{
            name: row[name]
            for name in (
                "attempt_id",
                "scope_id",
                "binding_name",
                "source_after",
                "source_through",
                "budget_source_through",
                "legacy_source_through",
                "target_source_through",
                "attempts",
                "requests",
                "tokens",
                "last_error_code",
                "retry_request_generation",
            )
        },
        error_code=row["error_code"],
        blocked_at=row["blocked_at"].replace(tzinfo=UTC),
        retried_at=None if row["retried_at"] is None else row["retried_at"].replace(tzinfo=UTC),
    )
